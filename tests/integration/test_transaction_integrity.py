"""Live PostgreSQL 16 regression tests for F-03 and sibling DB transaction integrity paths."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from src.app.config.settings import Settings
from src.app.infrastructure.database.base import now_utc
from src.app.infrastructure.database.session import DatabaseManager
from src.app.modules.admin.schemas import AdminConflictError
from src.app.modules.admin.service import AdminService
from src.app.modules.chat.direct_requests import DirectRequestService
from src.app.modules.chat.models import (
    ActiveChatParticipant,
    ChatMessage,
    ChatSession,
    DirectRequest,
    UserBlock,
)
from src.app.modules.chat.session_service import ChatService
from src.app.modules.matching.service import RandomMatchService
from src.app.modules.moderation.models import ModerationAction
from src.app.modules.profiles.service import ProfileData, ProfileService
from src.app.modules.users.models import User
from src.app.modules.users.service import UserService
from src.app.modules.wallet.models import WalletLedger
from src.app.modules.wallet.service import WalletService
from src.app.modules.wallet.settlement import ChatSettlementService


async def _seed_user(
    db: DatabaseManager,
    settings: Settings,
    tg_id: int,
    *,
    name: str,
    gender: str = "MALE",
) -> User:
    user, _ = await UserService(db).register_adult_user(tg_id, settings.business_timezone)
    await ProfileService(db).create_profile(
        tg_id,
        ProfileData(display_name=name, age=26, gender=gender, city="تهران"),
    )
    return user


async def _seed_active_chat(
    db: DatabaseManager,
    u1: User,
    u2: User,
    *,
    p1_sent: bool = False,
    p2_sent: bool = False,
    chat_type: str = "RANDOM",
) -> uuid.UUID:
    chat_id = uuid.uuid4()
    async with db.session() as session:
        session.add(
            ChatSession(
                id=chat_id,
                chat_type=chat_type,
                participant_one_id=u1.id,
                participant_two_id=u2.id,
                status="ACTIVE",
                participant_one_sent_msg=p1_sent,
                participant_two_sent_msg=p2_sent,
                is_charged=False,
            )
        )
        await session.flush()
        session.add_all(
            [
                ActiveChatParticipant(user_id=u1.id, chat_id=chat_id),
                ActiveChatParticipant(user_id=u2.id, chat_id=chat_id),
            ]
        )
    return chat_id


@pytest.mark.asyncio
async def test_restricted_sender_persists_termination_cleanup_and_single_settlement(
    migrated_postgres_db: tuple[str, Settings],
) -> None:
    """F-03: Restricted sender raises PermissionError without rolling back termination."""
    _, settings = migrated_postgres_db
    no_free_settings = settings.model_copy(update={"DAILY_FREE_COINS_QUOTA": 0})
    db = DatabaseManager(no_free_settings)
    await db.initialize()

    try:
        u1 = await _seed_user(db, no_free_settings, 971001, name="فرستنده", gender="MALE")
        u2 = await _seed_user(db, no_free_settings, 971002, name="گیرنده", gender="FEMALE")
        admin = await _seed_user(db, no_free_settings, 971003, name="ادمین", gender="MALE")

        w_svc = WalletService(db, no_free_settings)
        await w_svc.credit_purchased_coins(u1.id, 5, idempotency_key="f03_u1_seed", reason="seed")
        await w_svc.credit_purchased_coins(u2.id, 5, idempotency_key="f03_u2_seed", reason="seed")

        # Both participants already sent messages and chat is eligible for settlement
        chat_id = await _seed_active_chat(db, u1, u2, p1_sent=True, p2_sent=True)

        # Insert active CHAT_RESTRICTION directly (simulating out-of-band/race restriction)
        async with db.session() as session:
            ts = now_utc()
            session.add(
                ModerationAction(
                    user_id=u1.id,
                    action_type="CHAT_RESTRICTION",
                    moderator_id=admin.id,
                    reason="Restricted during active chat",
                    expires_at=ts + timedelta(hours=12),
                    created_at=ts,
                )
            )

        chat_svc = ChatService(db, no_free_settings)
        with pytest.raises(PermissionError, match="محدود"):
            await chat_svc.prepare_and_record_message(
                sender_user_id=u1.id,
                message_type="TEXT",
                text_content="پیام تست بعد از محدودیت",
            )

        # Verify DB state WAS committed, NOT rolled back
        async with db.session() as session:
            cs = (
                await session.execute(select(ChatSession).where(ChatSession.id == chat_id))
            ).scalar_one()
            assert cs.status == "ENDED"
            assert cs.end_reason == "REPORTED"
            assert cs.ended_at is not None
            assert cs.is_charged is True
            assert cs.charged_at is not None

            remaining_parts = (
                (
                    await session.execute(
                        select(ActiveChatParticipant).where(
                            ActiveChatParticipant.chat_id == chat_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert remaining_parts == []

            msg_count = (
                await session.execute(
                    select(func.count(ChatMessage.id)).where(ChatMessage.chat_id == chat_id)
                )
            ).scalar_one()
            assert msg_count == 0

            settle_ledgers = (
                await session.execute(
                    select(func.count(WalletLedger.id)).where(
                        WalletLedger.reference_id == str(chat_id)
                    )
                )
            ).scalar_one()
            assert settle_ledgers == 2

        assert (await w_svc.get_wallet_balance(u1.id)).purchased_coins == 4
        assert (await w_svc.get_wallet_balance(u2.id)).purchased_coins == 4

        # Subsequent settlement or message send must NOT charge again
        replay_settle = await ChatSettlementService(db, no_free_settings).settle_chat(
            chat_id, auto_allocate_daily=False
        )
        assert replay_settle.status == "ALREADY_CHARGED"
        assert (await w_svc.get_wallet_balance(u1.id)).purchased_coins == 4
        assert (await w_svc.get_wallet_balance(u2.id)).purchased_coins == 4

        with pytest.raises(LookupError):
            await chat_svc.prepare_and_record_message(
                sender_user_id=u2.id,
                message_type="TEXT",
                text_content="پیام بعدی",
            )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_restricted_and_suspended_participants_commit_chat_termination(
    migrated_postgres_db: tuple[str, Settings],
) -> None:
    """F-03: Restricted recipient and suspended/banned participants commit chat end & cleanup."""
    _, settings = migrated_postgres_db
    db = DatabaseManager(settings)
    await db.initialize()

    try:
        u1 = await _seed_user(db, settings, 972001, name="کاربر اول", gender="MALE")
        u2 = await _seed_user(db, settings, 972002, name="کاربر دوم", gender="FEMALE")
        admin = await _seed_user(db, settings, 972003, name="ناظر", gender="MALE")

        # Case 1: Recipient has active CHAT_RESTRICTION -> RuntimeError, end_reason='REPORTED'
        chat_id_1 = await _seed_active_chat(db, u1, u2, p1_sent=False, p2_sent=False)
        async with db.session() as session:
            ts = now_utc()
            session.add(
                ModerationAction(
                    user_id=u2.id,
                    action_type="CHAT_RESTRICTION",
                    moderator_id=admin.id,
                    reason="Recipient restricted",
                    expires_at=ts + timedelta(hours=6),
                    created_at=ts,
                )
            )

        chat_svc = ChatService(db, settings)
        with pytest.raises(RuntimeError, match="غیرفعال"):
            await chat_svc.prepare_and_record_message(
                sender_user_id=u1.id,
                message_type="TEXT",
                text_content="سلام",
            )

        async with db.session() as session:
            cs1 = (
                await session.execute(select(ChatSession).where(ChatSession.id == chat_id_1))
            ).scalar_one()
            assert cs1.status == "ENDED"
            assert cs1.end_reason == "REPORTED"
            assert cs1.ended_at is not None
            assert cs1.is_charged is False
            parts1 = (
                (
                    await session.execute(
                        select(ActiveChatParticipant).where(
                            ActiveChatParticipant.chat_id == chat_id_1
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert parts1 == []

        # Case 2: Sender becomes SUSPENDED (non-expired) -> PermissionError, PARTNER_LEFT
        u3 = await _seed_user(db, settings, 972004, name="کاربر سوم", gender="FEMALE")
        chat_id_2 = await _seed_active_chat(db, u1, u3, p1_sent=True, p2_sent=False)
        async with db.session() as session:
            db_u1 = (await session.execute(select(User).where(User.id == u1.id))).scalar_one()
            db_u1.status = "SUSPENDED"
            db_u1.suspended_until = now_utc() + timedelta(hours=24)
            db_u1.suspension_reason = "Temp suspension"

        with pytest.raises(PermissionError, match="محدود"):
            await chat_svc.prepare_and_record_message(
                sender_user_id=u1.id,
                message_type="TEXT",
                text_content="تست تعلیق",
            )

        async with db.session() as session:
            cs2 = (
                await session.execute(select(ChatSession).where(ChatSession.id == chat_id_2))
            ).scalar_one()
            assert cs2.status == "ENDED"
            assert cs2.end_reason == "PARTNER_LEFT"
            assert cs2.ended_at is not None
            parts2 = (
                (
                    await session.execute(
                        select(ActiveChatParticipant).where(
                            ActiveChatParticipant.chat_id == chat_id_2
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert parts2 == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_bidirectional_block_commits_chat_termination_and_single_settlement(
    migrated_postgres_db: tuple[str, Settings],
) -> None:
    """F-03: Block in prepare_and_record_message commits ENDED/BLOCKED, cleanup, settlement."""
    _, settings = migrated_postgres_db
    no_free_settings = settings.model_copy(update={"DAILY_FREE_COINS_QUOTA": 0})
    db = DatabaseManager(no_free_settings)
    await db.initialize()

    try:
        u1 = await _seed_user(db, no_free_settings, 973001, name="آلیس", gender="FEMALE")
        u2 = await _seed_user(db, no_free_settings, 973002, name="باب", gender="MALE")

        w_svc = WalletService(db, no_free_settings)
        await w_svc.credit_purchased_coins(u1.id, 4, idempotency_key="blk_u1", reason="seed")
        await w_svc.credit_purchased_coins(u2.id, 4, idempotency_key="blk_u2", reason="seed")

        chat_id = await _seed_active_chat(db, u1, u2, p1_sent=True, p2_sent=True)

        # Insert UserBlock directly (simulating race/reverse block present while chat still ACTIVE)
        async with db.session() as session:
            session.add(
                UserBlock(
                    blocker_id=u2.id,
                    blocked_id=u1.id,
                    reason="test_block",
                    created_at=now_utc(),
                )
            )

        chat_svc = ChatService(db, no_free_settings)
        with pytest.raises(PermissionError, match="مسدودسازی"):
            await chat_svc.prepare_and_record_message(
                sender_user_id=u1.id,
                message_type="TEXT",
                text_content="پیام بعد از بلاک",
            )

        async with db.session() as session:
            cs = (
                await session.execute(select(ChatSession).where(ChatSession.id == chat_id))
            ).scalar_one()
            assert cs.status == "ENDED"
            assert cs.end_reason == "BLOCKED"
            assert cs.ended_at is not None
            assert cs.is_charged is True

            parts = (
                (
                    await session.execute(
                        select(ActiveChatParticipant).where(
                            ActiveChatParticipant.chat_id == chat_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert parts == []

            msg_count = (
                await session.execute(
                    select(func.count(ChatMessage.id)).where(ChatMessage.chat_id == chat_id)
                )
            ).scalar_one()
            assert msg_count == 0

        assert (await w_svc.get_wallet_balance(u1.id)).purchased_coins == 3
        assert (await w_svc.get_wallet_balance(u2.id)).purchased_coins == 3
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_sibling_expired_suspension_reconciliation_not_rolled_back_on_error(
    migrated_postgres_db: tuple[str, Settings],
) -> None:
    """Audit siblings: expired suspension reconciliation persists on domain errors."""
    from src.app.modules.admin.models import AdminUser

    _, settings = migrated_postgres_db
    db = DatabaseManager(settings)
    await db.initialize()

    try:
        admin_user = await _seed_user(db, settings, 974001, name="ادمین", gender="MALE")
        u_restore = await _seed_user(db, settings, 974002, name="تعلیق منقضی ۱", gender="FEMALE")
        u_match = await _seed_user(db, settings, 974003, name="تعلیق منقضی ۲", gender="MALE")
        u_req = await _seed_user(db, settings, 974004, name="درخواست دهنده", gender="FEMALE")

        past = now_utc() - timedelta(hours=2)
        future = now_utc() + timedelta(hours=12)
        async with db.session() as session:
            session.add(
                AdminUser(
                    user_id=admin_user.id,
                    role="SUPER_ADMIN",
                    is_active=True,
                )
            )
            db_r = (await session.execute(select(User).where(User.id == u_restore.id))).scalar_one()
            db_r.status = "SUSPENDED"
            db_r.suspended_until = past
            db_r.suspension_reason = "Expired"

            db_m = (await session.execute(select(User).where(User.id == u_match.id))).scalar_one()
            db_m.status = "SUSPENDED"
            db_m.suspended_until = past
            db_m.suspension_reason = "Expired"
            session.add(
                ModerationAction(
                    user_id=u_match.id,
                    action_type="CHAT_RESTRICTION",
                    moderator_id=admin_user.id,
                    reason="Chat restricted",
                    expires_at=future,
                    created_at=now_utc(),
                )
            )

            # Expired direct request + live pending direct request on u_req -> u_restore
            session.add(
                DirectRequest(
                    requester_id=u_req.id,
                    target_id=u_restore.id,
                    status="PENDING",
                    expires_at=now_utc() + timedelta(hours=20),
                )
            )

        # 1. AdminService.restore_user_access reconciles suspension before AdminConflictError
        admin_svc = AdminService(db, settings)
        with pytest.raises(AdminConflictError):
            await admin_svc.restore_user_access(
                admin_user.telegram_user_id,
                target_public_id=u_restore.public_id,
                reason="Check restore",
            )

        async with db.session() as session:
            refreshed_r = (
                await session.execute(select(User).where(User.id == u_restore.id))
            ).scalar_one()
            assert refreshed_r.status == "ACTIVE"
            assert refreshed_r.suspended_until is None

        # 2. RandomMatchService reconciles suspension before PermissionError on CHAT_RESTRICTION
        matcher = RandomMatchService(db, redis_manager=None)
        with pytest.raises(PermissionError, match="محدود"):
            await matcher.enter_queue_and_find_match(u_match.id)

        async with db.session() as session:
            refreshed_m = (
                await session.execute(select(User).where(User.id == u_match.id))
            ).scalar_one()
            assert refreshed_m.status == "ACTIVE"
            assert refreshed_m.suspended_until is None

        # 3. DirectRequestService reconciles target suspension before duplicate ValueError
        async with db.session() as session:
            db_r2 = (
                await session.execute(select(User).where(User.id == u_restore.id))
            ).scalar_one()
            db_r2.status = "SUSPENDED"
            db_r2.suspended_until = past
            db_r2.suspension_reason = "Expired again"

        dr_svc = DirectRequestService(db)
        with pytest.raises(ValueError, match="قبلاً"):
            await dr_svc.send_direct_request(u_req.id, u_restore.public_id)

        async with db.session() as session:
            refreshed_r2 = (
                await session.execute(select(User).where(User.id == u_restore.id))
            ).scalar_one()
            assert refreshed_r2.status == "ACTIVE"
            assert refreshed_r2.suspended_until is None
    finally:
        await db.close()
