"""Unit tests for TASK014 user-owned blocking confirmation, unblocking, and escalations."""

import html
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message
from aiogram.types import User as TelegramUser
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.app.bot.handlers.admin import format_admin_user_detail, format_escalation_detail
from src.app.bot.handlers.blocking import (
    handle_block_cancel_callback,
    handle_block_confirm_callback,
)
from src.app.bot.handlers.chat import (
    handle_block_partner_callback,
    handle_block_partner_message,
)
from src.app.bot.handlers.connections import (
    handle_blocked_users_list_callback,
    handle_connection_block_callback,
    handle_connections_menu_entry,
    handle_unblock_user_callback,
)
from src.app.bot.handlers.discovery import handle_discovery_block_callback
from src.app.bot.keyboards.admin import (
    CB_ADM_ESC_CLAIM_PREFIX,
    CB_ADM_ESC_RESOLVE_PREFIX,
    get_escalation_alert_keyboard,
    get_escalation_detail_keyboard,
    get_escalation_queue_keyboard,
)
from src.app.bot.keyboards.chat import (
    BTN_BLOCK_CONFIRM_NO,
    BTN_BLOCK_CONFIRM_YES,
    BTN_CHAT_BLOCK,
    BTN_MANAGE_BLOCKED_USERS,
    CB_BLK_CANCEL_PREFIX,
    CB_BLK_CONFIRM_PREFIX,
    CB_CHAT_BLK_PREFIX,
    CB_CONN_BLK_PREFIX,
    MSG_BLOCK_CONFIRM,
    get_block_confirmation_keyboard,
    get_blocked_users_list_keyboard,
    get_connections_list_keyboard,
    get_empty_connections_keyboard,
)
from src.app.bot.keyboards.discovery import CB_DISC_BLK_PREFIX
from src.app.bot.keyboards.onboarding import MAIN_MENU_BUTTONS
from src.app.config.settings import Settings
from src.app.modules.admin.rbac import ROLE_MODERATOR, ROLE_SUPER_ADMIN, ROLE_SUPPORT
from src.app.modules.admin.schemas import (
    AdminUserDetailDTO,
    ModerationEscalationDetailDTO,
    ModerationEscalationItemDTO,
    ModerationEscalationPageDTO,
)
from src.app.modules.chat.connections import (
    BlockedUserItemDTO,
    ConnectionAndBlockService,
    ConnectionItemDTO,
)
from src.app.modules.chat.models import (
    ActiveChatParticipant,
    ChatSession,
    UserBlock,
    UserConnection,
)
from src.app.modules.moderation.models import Report
from src.app.modules.moderation.service import ReportService
from src.app.modules.profiles.service import ProfileData, ProfileService
from src.app.modules.users.service import UserService


class SQLiteDBWrapper:
    """SQLite DatabaseManager adapter for handler unit tests."""

    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.session_factory = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autocommit=False,
            autoflush=False,
        )

    @asynccontextmanager
    async def session(self):
        async with self.session_factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise


def _make_state(user_id: int) -> FSMContext:
    storage = MemoryStorage()
    return FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=user_id, user_id=user_id))


def _make_message(telegram_id: int, text: str, bot: MagicMock | None = None) -> MagicMock:
    msg = MagicMock(spec=Message)
    msg.text = text
    tg_user = MagicMock(spec=TelegramUser)
    tg_user.id = telegram_id
    tg_user.is_bot = False
    msg.from_user = tg_user
    msg.answer = AsyncMock()
    msg.bot = bot or MagicMock(send_message=AsyncMock())
    return msg


def _make_callback(telegram_id: int, data: str, bot: MagicMock | None = None) -> MagicMock:
    cb = MagicMock(spec=CallbackQuery)
    cb.data = data
    tg_user = MagicMock(spec=TelegramUser)
    tg_user.id = telegram_id
    tg_user.is_bot = False
    cb.from_user = tg_user
    cb.answer = AsyncMock()
    cb.bot = bot or MagicMock(send_message=AsyncMock())
    msg = MagicMock(spec=Message)
    msg.answer = AsyncMock()
    msg.edit_reply_markup = AsyncMock()
    cb.message = msg
    return cb


def test_task014_persian_copy_main_menu_integrity_and_callback_byte_limits() -> None:
    """Verify exact Persian strings, unchanged 7-button main menu, and 64-byte limits."""
    assert len(MAIN_MENU_BUTTONS) == 7
    assert BTN_MANAGE_BLOCKED_USERS not in MAIN_MENU_BUTTONS
    assert MSG_BLOCK_CONFIRM == "آیا مطمئن هستید که میخواهید این کاربر را مسدود کنید؟"
    assert BTN_BLOCK_CONFIRM_YES == "بله، مسدود کن"
    assert BTN_BLOCK_CONFIRM_NO == "خیر، انصراف"
    assert BTN_MANAGE_BLOCKED_USERS == "مدیریت کاربران مسدودشده"

    now = datetime.now(UTC)
    long_pid = "usr_" + ("x" * 28)
    confirm_kb = get_block_confirmation_keyboard("abcdef123456")
    yes_btn, no_btn = confirm_kb.inline_keyboard[0]
    assert yes_btn.text == BTN_BLOCK_CONFIRM_YES
    assert no_btn.text == BTN_BLOCK_CONFIRM_NO

    empty_conn_kb = get_empty_connections_keyboard()
    assert any(
        btn.text == BTN_MANAGE_BLOCKED_USERS for row in empty_conn_kb.inline_keyboard for btn in row
    )

    conn_kb = get_connections_list_keyboard(
        [
            ConnectionItemDTO(
                connection_id=1,
                public_id=long_pid,
                display_name="علی",
                age=25,
                gender="MALE",
                city="تهران",
                bio=None,
                last_activity_at=now,
                established_at=now,
                is_public=True,
                in_active_chat=False,
            )
        ]
    )
    assert any(
        btn.text == BTN_MANAGE_BLOCKED_USERS for row in conn_kb.inline_keyboard for btn in row
    )

    blocked_kb = get_blocked_users_list_keyboard(
        [BlockedUserItemDTO(public_id=long_pid, display_name="سارا", blocked_at=now)]
    )
    esc_page = ModerationEscalationPageDTO(
        items=(
            ModerationEscalationItemDTO(
                id=999999,
                reported_public_id=long_pid,
                reported_account_status="ACTIVE",
                distinct_reporter_count=6,
                window_days=30,
                status="OPEN",
                trigger_report_id=123456,
                alert_sent_at=now,
                created_at=now,
            ),
        ),
        total_count=10,
        offset=5,
        limit=5,
        has_prev=True,
        has_next=False,
        status_filter="OPEN",
    )
    esc_detail = ModerationEscalationDetailDTO(
        id=999999,
        reported_public_id=long_pid,
        reported_account_status="ACTIVE",
        reported_is_chat_restricted=False,
        distinct_reporter_count=6,
        rolling_30d_distinct_reporters=6,
        window_days=30,
        window_start_at=now - timedelta(days=30),
        window_end_at=now,
        status="OPEN",
        trigger_report_id=123456,
        alert_sent_at=now,
        alert_recipient_count=2,
        reviewed_by_public_id=None,
        reviewed_at=None,
        resolution_notes=None,
        recent_report_ids=(123456, 123455),
        created_at=now,
        updated_at=now,
    )

    # RBAC visibility on escalation detail keyboard
    support_esc_cbs = [
        btn.callback_data
        for row in get_escalation_detail_keyboard(esc_detail, ROLE_SUPPORT).inline_keyboard
        for btn in row
    ]
    assert not any(cb.startswith(CB_ADM_ESC_CLAIM_PREFIX) for cb in support_esc_cbs)
    assert not any(cb.startswith(CB_ADM_ESC_RESOLVE_PREFIX) for cb in support_esc_cbs)

    mod_esc_cbs = [
        btn.callback_data
        for row in get_escalation_detail_keyboard(esc_detail, ROLE_MODERATOR).inline_keyboard
        for btn in row
    ]
    assert any(cb.startswith(CB_ADM_ESC_CLAIM_PREFIX) for cb in mod_esc_cbs)
    assert any(cb.startswith(CB_ADM_ESC_RESOLVE_PREFIX) for cb in mod_esc_cbs)

    for kb in (
        confirm_kb,
        empty_conn_kb,
        conn_kb,
        blocked_kb,
        get_escalation_alert_keyboard(999999, long_pid),
        get_escalation_queue_keyboard(esc_page),
        get_escalation_detail_keyboard(esc_detail, ROLE_SUPER_ADMIN),
    ):
        for row in kb.inline_keyboard:
            for btn in row:
                assert btn.callback_data is not None
                assert len(btn.callback_data.encode("utf-8")) <= 64


def test_escalation_formatters_html_escape_and_never_leak_telegram_ids(
    test_settings: Settings,
) -> None:
    """Verify escalation detail and user detail include 30d counts, escape HTML, and hide TG IDs."""
    now = datetime.now(UTC)
    user_dto = AdminUserDetailDTO(
        user_id=77,
        public_id="usr_esc_test_01",
        account_status="ACTIVE",
        age_18_plus_declared=True,
        created_at=now,
        last_activity_at=now,
        suspended_until=None,
        suspension_reason=None,
        is_chat_restricted=False,
        chat_restriction_reason=None,
        chat_restriction_expires_at=None,
        admin_role=None,
        admin_is_active=None,
        display_name="<Evil>",
        age=23,
        gender="MALE",
        city="تهران",
        profile_completion_status="COMPLETED",
        profile_visibility="PUBLIC",
        in_active_chat=False,
        reports_against_count=6,
        reports_submitted_count=0,
        recent_actions=(),
        distinct_reporters_30d=5,
        active_escalation_id=42,
    )
    rendered_user = format_admin_user_detail(user_dto, test_settings)
    assert "۵ نفر" in rendered_user or "5 نفر" in rendered_user
    assert "#42" in rendered_user
    assert html.escape("<Evil>") in rendered_user

    esc_detail = ModerationEscalationDetailDTO(
        id=42,
        reported_public_id="usr_esc_test_01",
        reported_account_status="ACTIVE",
        reported_is_chat_restricted=False,
        distinct_reporter_count=5,
        rolling_30d_distinct_reporters=5,
        window_days=30,
        window_start_at=now - timedelta(days=30),
        window_end_at=now,
        status="RESOLVED",
        trigger_report_id=501,
        alert_sent_at=now,
        alert_recipient_count=2,
        reviewed_by_public_id="usr_mod_99",
        reviewed_at=now,
        resolution_notes="<script>checked</script> & cleared",
        recent_report_ids=(501, 500),
        created_at=now,
        updated_at=now,
    )
    rendered_esc = format_escalation_detail(esc_detail, test_settings)
    assert "#42" in rendered_esc
    assert "5 نفر" in rendered_esc
    assert html.escape("<script>checked</script> & cleared") in rendered_esc
    assert "123456789" not in rendered_esc


@pytest.mark.asyncio
async def test_all_block_triggers_require_confirmation_and_reject_stale_replay(
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    """Verify Discovery, Connections, and Chat block paths require two-step confirmation."""
    db = SQLiteDBWrapper(sqlite_engine)
    user_svc = UserService(db)
    prof_svc = ProfileService(db)

    u1, _ = await user_svc.register_adult_user(910001, test_settings.business_timezone)
    u2, _ = await user_svc.register_adult_user(910002, test_settings.business_timezone)
    await prof_svc.create_profile(
        910001, ProfileData(display_name="کاربر یک", age=25, gender="MALE")
    )
    await prof_svc.create_profile(
        910002, ProfileData(display_name="کاربر دو", age=24, gender="FEMALE")
    )

    chat_id = uuid.uuid4()
    async with db.session() as session:
        session.add(
            ChatSession(
                id=chat_id,
                chat_type="RANDOM",
                participant_one_id=u1.id,
                participant_two_id=u2.id,
                status="ACTIVE",
                is_charged=False,
            )
        )
        await session.flush()
        session.add_all(
            [
                ActiveChatParticipant(user_id=u1.id, chat_id=chat_id),
                ActiveChatParticipant(user_id=u2.id, chat_id=chat_id),
                UserConnection(user_id=u1.id, connected_user_id=u2.id, status="ACTIVE"),
                UserConnection(user_id=u2.id, connected_user_id=u1.id, status="ACTIVE"),
            ]
        )

    state = _make_state(910001)

    # 1. Discovery block prompts confirmation without creating UserBlock
    cb_disc = _make_callback(910001, f"{CB_DISC_BLK_PREFIX}{u2.public_id}")
    await handle_discovery_block_callback(cb_disc, state, db_manager=db, settings=test_settings)
    assert cb_disc.message.answer.call_args[0][0] == MSG_BLOCK_CONFIRM
    pending = (await state.get_data())["pending_block_confirm"]
    assert pending["mode"] == "USER"

    # Cancel aborts cleanly with zero side effects
    cb_cancel = _make_callback(910001, f"{CB_BLK_CANCEL_PREFIX}{pending['token']}")
    await handle_block_cancel_callback(cb_cancel, state, db_manager=db, settings=test_settings)
    assert (await state.get_data()).get("pending_block_confirm") is None

    # 2. Connection block prompts confirmation without creating UserBlock
    cb_conn = _make_callback(910001, f"{CB_CONN_BLK_PREFIX}{u2.public_id}")
    await handle_connection_block_callback(cb_conn, state, db_manager=db, settings=test_settings)
    assert cb_conn.message.answer.call_args[0][0] == MSG_BLOCK_CONFIRM
    pending_conn = (await state.get_data())["pending_block_confirm"]

    # Wrong token is rejected cleanly with alert
    cb_wrong = _make_callback(910001, f"{CB_BLK_CONFIRM_PREFIX}wrongtoken")
    await handle_block_confirm_callback(cb_wrong, state, db_manager=db, settings=test_settings)
    assert cb_wrong.answer.call_args.kwargs.get("show_alert") is True

    # Cancel connection block cleanly
    cb_cancel_conn = _make_callback(910001, f"{CB_BLK_CANCEL_PREFIX}{pending_conn['token']}")
    await handle_block_cancel_callback(cb_cancel_conn, state, db_manager=db, settings=test_settings)

    # 3. Chat reply button prompts confirmation without ending chat
    msg_blk = _make_message(910001, BTN_CHAT_BLOCK)
    await handle_block_partner_message(msg_blk, state, db_manager=db, settings=test_settings)
    assert msg_blk.answer.call_args[0][0] == MSG_BLOCK_CONFIRM
    chat_pending = (await state.get_data())["pending_block_confirm"]
    assert chat_pending["mode"] == "CHAT"

    # Cancel chat block restores active chat keyboard and preserves chat ACTIVE
    cb_cancel_chat = _make_callback(910001, f"{CB_BLK_CANCEL_PREFIX}{chat_pending['token']}")
    await handle_block_cancel_callback(cb_cancel_chat, state, db_manager=db, settings=test_settings)
    assert "گفتگوی شما همچنان فعال است" in cb_cancel_chat.message.answer.call_args[0][0]

    # 4. Inline chat block prompt -> confirm executes block & ends chat -> replay fails
    cb_chat_blk = _make_callback(910001, f"{CB_CHAT_BLK_PREFIX}{chat_id.hex}")
    await handle_block_partner_callback(cb_chat_blk, state, db_manager=db, settings=test_settings)
    assert cb_chat_blk.message.answer.call_args[0][0] == MSG_BLOCK_CONFIRM
    confirm_token = (await state.get_data())["pending_block_confirm"]["token"]

    cb_confirm = _make_callback(910001, f"{CB_BLK_CONFIRM_PREFIX}{confirm_token}")
    await handle_block_confirm_callback(cb_confirm, state, db_manager=db, settings=test_settings)

    # Replay of same confirmation token MUST be rejected
    cb_replay = _make_callback(910001, f"{CB_BLK_CONFIRM_PREFIX}{confirm_token}")
    await handle_block_confirm_callback(cb_replay, state, db_manager=db, settings=test_settings)
    assert cb_replay.answer.call_args.kwargs.get("show_alert") is True

    async with db.session() as session:
        blk_cnt = (await session.execute(select(func.count(UserBlock.blocker_id)))).scalar_one()
        rep_cnt = (await session.execute(select(func.count(Report.id)))).scalar_one()
        chat_row = (
            await session.execute(select(ChatSession).where(ChatSession.id == chat_id))
        ).scalar_one()
        assert blk_cnt == 1
        assert rep_cnt == 0  # Strict block vs report separation
        assert chat_row.status == "ENDED"
        assert chat_row.end_reason == "BLOCKED"


@pytest.mark.asyncio
async def test_unblock_preserves_reverse_block_and_handles_empty_connections(
    sqlite_engine: AsyncEngine,
    test_settings: Settings,
) -> None:
    """Verify unblock entry works with 0 connections, hides reverse blocks, and is directional."""
    db = SQLiteDBWrapper(sqlite_engine)
    user_svc = UserService(db)
    prof_svc = ProfileService(db)
    conn_svc = ConnectionAndBlockService(db, test_settings)

    u1, _ = await user_svc.register_adult_user(920001, test_settings.business_timezone)
    u2, _ = await user_svc.register_adult_user(920002, test_settings.business_timezone)
    await prof_svc.create_profile(920001, ProfileData(display_name="آلیس", age=25, gender="MALE"))
    await prof_svc.create_profile(920002, ProfileData(display_name="بابک", age=26, gender="FEMALE"))

    # Empty connections screen still contains "مدیریت کاربران مسدودشده"
    state = _make_state(920001)
    msg_conn = _make_message(920001, "👥 ارتباط‌های من")
    await handle_connections_menu_entry(msg_conn, state, db_manager=db, settings=test_settings)
    markup = msg_conn.answer.call_args.kwargs["reply_markup"]
    assert any(
        btn.text == BTN_MANAGE_BLOCKED_USERS for row in markup.inline_keyboard for btn in row
    )

    # Mutual blocking: A blocks B AND B blocks A
    await conn_svc.block_user(u1.id, u2.public_id, reason="TEST")
    await conn_svc.block_user(u2.id, u1.public_id, reason="TEST")

    # A sees B in A's blocked list; A unblocks B via handler
    cb_list = _make_callback(920001, "blk:list:0")
    await handle_blocked_users_list_callback(cb_list, db_manager=db, settings=test_settings)
    list_kb = cb_list.message.answer.call_args.kwargs["reply_markup"]
    assert any(u2.public_id in btn.callback_data for row in list_kb.inline_keyboard for btn in row)

    cb_unblk = _make_callback(920001, f"blk:un:{u2.public_id}")
    await handle_unblock_user_callback(cb_unblk, db_manager=db, settings=test_settings)

    # Only (u1, u2) removed; (u2, u1) remains intact
    assert await conn_svc.list_blocked_users(u1.id) == []
    b_list = await conn_svc.list_blocked_users(u2.id)
    assert len(b_list) == 1 and b_list[0].public_id == u1.public_id
    assert await conn_svc.is_blocked(u1.id, u2.id) is True

    # Re-unblocking stale button shows alert cleanly
    cb_stale = _make_callback(920001, f"blk:un:{u2.public_id}")
    await handle_unblock_user_callback(cb_stale, db_manager=db, settings=test_settings)
    assert cb_stale.answer.call_args.kwargs.get("show_alert") is True

    # Report never creates UserBlock
    await ReportService(db).submit_report(
        reporter_user_id=u1.id,
        reported_user_id=u2.id,
        category="HARASSMENT",
        description="test",
    )
    assert await conn_svc.list_blocked_users(u1.id) == []
