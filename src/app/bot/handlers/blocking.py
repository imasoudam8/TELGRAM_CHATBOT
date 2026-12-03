"""Shared Telegram handlers for mandatory two-step user block confirmation."""

import html
import logging
import secrets
import uuid

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from src.app.bot.handlers.common import (
    MSG_GENERIC_ERROR,
    load_authorized_user,
    reply_with_auth_error,
)
from src.app.bot.keyboards.chat import (
    CB_BLK_CANCEL_PREFIX,
    CB_BLK_CONFIRM_PREFIX,
    MSG_BLOCK_CONFIRM,
    get_active_chat_reply_keyboard,
    get_block_confirmation_keyboard,
)
from src.app.bot.keyboards.onboarding import get_main_menu_keyboard
from src.app.config.settings import Settings, get_settings
from src.app.infrastructure.database.session import DatabaseManager, get_database_manager
from src.app.modules.chat.connections import ConnectionAndBlockService
from src.app.modules.chat.session_service import ChatService
from src.app.modules.notifications.service import NotificationService

logger = logging.getLogger(__name__)

MSG_BLOCK_CONFIRM_EXPIRED = "این درخواست تأیید منقضی شده یا قبلاً پردازش شده است."


async def prompt_block_confirmation_for_user(
    target_message: Message,
    state: FSMContext,
    *,
    target_public_id: str,
    reason: str,
) -> None:
    """Ask for explicit confirmation before executing a profile/connection block."""
    token = secrets.token_hex(6)
    await state.update_data(
        pending_block_confirm={
            "token": token,
            "mode": "USER",
            "target_pid": target_public_id,
            "reason": reason,
        }
    )
    await target_message.answer(
        MSG_BLOCK_CONFIRM,
        reply_markup=get_block_confirmation_keyboard(token),
    )


async def prompt_block_confirmation_for_chat(
    target_message: Message,
    state: FSMContext,
    *,
    chat_id: uuid.UUID,
    reason: str = "CHAT_BLOCK",
) -> None:
    """Ask for explicit confirmation before blocking an active chat partner."""
    token = secrets.token_hex(6)
    await state.update_data(
        pending_block_confirm={
            "token": token,
            "mode": "CHAT",
            "chat_id": chat_id.hex,
            "reason": reason,
        }
    )
    await target_message.answer(
        MSG_BLOCK_CONFIRM,
        reply_markup=get_block_confirmation_keyboard(token),
    )


async def handle_block_confirm_callback(
    callback: CallbackQuery,
    state: FSMContext,
    db_manager: DatabaseManager | None = None,
    settings: Settings | None = None,
) -> None:
    """Execute user-owned block only after explicit confirmation button click."""
    if callback.from_user is None or not isinstance(callback.message, Message):
        await callback.answer()
        return

    token = (callback.data or "").replace(CB_BLK_CONFIRM_PREFIX, "", 1).strip()
    data = await state.get_data()
    pending = data.get("pending_block_confirm")
    if not token or not isinstance(pending, dict) or pending.get("token") != token:
        await callback.answer(MSG_BLOCK_CONFIRM_EXPIRED, show_alert=True)
        return

    # Single-use anti-replay: clear token before performing mutation
    await state.update_data(pending_block_confirm=None)

    resolved_settings = settings or get_settings()
    resolved_db = db_manager or get_database_manager(resolved_settings)

    try:
        user, err = await load_authorized_user(
            resolved_db, callback.from_user.id, settings=resolved_settings
        )
        if err is not None or user is None:
            await callback.answer()
            await reply_with_auth_error(callback, err or MSG_GENERIC_ERROR)
            return

        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

        conn_svc = ConnectionAndBlockService(resolved_db, resolved_settings)
        mode = pending.get("mode")

        if mode == "CHAT":
            chat_hex = str(pending.get("chat_id") or "")
            try:
                chat_id = uuid.UUID(hex=chat_hex)
            except ValueError:
                await callback.answer(MSG_BLOCK_CONFIRM_EXPIRED, show_alert=True)
                return

            blk_result = await conn_svc.block_active_chat_partner(
                user.id,
                chat_id,
                reason=str(pending.get("reason") or "CHAT_BLOCK"),
            )
            await callback.answer("کاربر مسدود شد 🚫")
            await callback.message.answer(
                "🚫 مخاطب مسدود شد و گفتگو بلافاصله پایان یافت.",
                reply_markup=get_main_menu_keyboard(),
            )
            if blk_result.terminated_partner_telegram_id:
                await NotificationService().send_safe_message(
                    callback.bot,
                    blk_result.terminated_partner_telegram_id,
                    "⚠️ گفتگوی فعال شما پایان یافت.",
                    reply_markup=get_main_menu_keyboard(),
                )
            return

        if mode == "USER":
            target_pid = str(pending.get("target_pid") or "").strip()
            reason = str(pending.get("reason") or "USER_BLOCK")
            blk_result = await conn_svc.block_user(user.id, target_pid, reason=reason)
            await callback.answer("کاربر مسدود شد 🚫")
            await callback.message.answer(
                f"🚫 کاربر <code>{html.escape(target_pid)}</code> با موفقیت مسدود شد و "
                "دیگر امکان برقراری ارتباط یا مشاهده پروفایل وجود نخواهد داشت.",
                reply_markup=get_main_menu_keyboard(),
            )
            if blk_result.terminated_partner_telegram_id:
                await NotificationService().send_safe_message(
                    callback.bot,
                    blk_result.terminated_partner_telegram_id,
                    "⚠️ گفتگوی فعال شما پایان یافت.",
                    reply_markup=get_main_menu_keyboard(),
                )
            return

        await callback.answer(MSG_BLOCK_CONFIRM_EXPIRED, show_alert=True)
    except LookupError:
        await callback.answer("این گفتگو یا کاربر دیگر در دسترس نیست.", show_alert=True)
    except (ValueError, PermissionError) as domain_err:
        await callback.answer(str(domain_err)[:180], show_alert=True)
    except Exception as exc:
        logger.error("Error confirming user block: %s", type(exc).__name__)
        await callback.answer()
        await callback.message.answer(MSG_GENERIC_ERROR)


async def handle_block_cancel_callback(
    callback: CallbackQuery,
    state: FSMContext,
    db_manager: DatabaseManager | None = None,
    settings: Settings | None = None,
) -> None:
    """Abort blocking cleanly without side effects and restore appropriate UI."""
    if callback.from_user is None or not isinstance(callback.message, Message):
        await callback.answer()
        return

    token = (callback.data or "").replace(CB_BLK_CANCEL_PREFIX, "", 1).strip()
    data = await state.get_data()
    pending = data.get("pending_block_confirm")
    if not token or not isinstance(pending, dict) or pending.get("token") != token:
        await callback.answer(MSG_BLOCK_CONFIRM_EXPIRED, show_alert=True)
        return

    await state.update_data(pending_block_confirm=None)
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    await callback.answer("عملیات مسدودسازی لغو شد.")

    mode = pending.get("mode")
    if mode == "CHAT":
        resolved_settings = settings or get_settings()
        resolved_db = db_manager or get_database_manager(resolved_settings)
        try:
            user, _ = await load_authorized_user(
                resolved_db, callback.from_user.id, settings=resolved_settings
            )
            if user is not None:
                chat_svc = ChatService(resolved_db, resolved_settings)
                active = await chat_svc.get_active_chat_by_user_id(user.id)
                if active is not None:
                    await callback.message.answer(
                        "عملیات مسدودسازی لغو شد. گفتگوی شما همچنان فعال است.",
                        reply_markup=get_active_chat_reply_keyboard(),
                    )
                    return
        except Exception as exc:
            logger.error("Error restoring chat UI after block cancel: %s", type(exc).__name__)

    await callback.message.answer("عملیات مسدودسازی لغو شد.")
