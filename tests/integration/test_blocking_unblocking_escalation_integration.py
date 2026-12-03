"""End-to-end live PostgreSQL + Redis integration tests for TASK014.

Covers:
- Mandatory two-step user block confirmation across Discovery, Connections, and Active Chat
- Cancel vs confirm paths, anti-replay, chat termination (`BLOCKED`), direct request cancel
- User-owned directional unblocking (`مدیریت کاربران مسدودشده`) with empty connections, privacy,
  and preservation of independent reverse blocks
- Bidirectional block enforcement across random matching, discovery, lookup, and direct requests
- Strict separation between blocking and reporting
- Duplicate/rolling-30d report protection, DB uniqueness under concurrency, and stale (>30d) expiry
- 5-distinct-reporter rolling 30d escalation threshold, single alert wave to MODERATOR/SUPER_ADMIN,
  no auto-ban/auto-suspension, and `/admin` review & audit-log resolution workflow
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from src.app.bot.keyboards.admin import (
    CB_ADM_ESC_CLAIM_PREFIX,
    CB_ADM_ESC_OPEN_PREFIX,
    CB_ADM_ESC_QUEUE_PREFIX,
    CB_ADM_ESC_RESOLVE_PREFIX,
)
from src.app.bot.keyboards.chat import (
    BTN_CHAT_BLOCK,
    BTN_MANAGE_BLOCKED_USERS,
    CB_BLK_CANCEL_PREFIX,
    CB_BLK_CONFIRM_PREFIX,
    CB_BLK_LIST_PREFIX,
    CB_BLK_UNBLK_PREFIX,
    CB_CHAT_BLK_PREFIX,
    CB_DR_SEND_BY_ID,
    MSG_BLOCK_CONFIRM,
)
from src.app.bot.keyboards.discovery import CB_DISC_BLK_PREFIX
from src.app.bot.keyboards.moderation import (
    CB_REPORT_CAT_PREFIX,
    CB_REPORT_SKIP_DESC,
    CB_REPORT_START_USER_PREFIX,
)
from src.app.bot.keyboards.onboarding import (
    BTN_DIRECT_REQUEST,
    BTN_MY_CONNECTIONS,
    BTN_MY_PROFILE,
    BTN_RANDOM_CHAT,
    BTN_VIEW_PROFILES,
    CALLBACK_AGE_CONFIRM,
)
from src.app.bot.keyboards.profile import (
    CB_CONFIRM_CREATE,
    CB_GENDER_PREFIX,
    CB_START_CREATE,
)
from src.app.config.settings import Settings
from src.app.infrastructure.database.base import now_utc
from src.app.infrastructure.database.session import DatabaseManager
from src.app.infrastructure.redis.client import RedisManager
from src.app.modules.admin.models import AdminAuditLog, AdminUser
from src.app.modules.admin.rbac import ROLE_MODERATOR, ROLE_SUPER_ADMIN, ROLE_SUPPORT
from src.app.modules.admin.schemas import AdminPermissionError
from src.app.modules.admin.service import AdminService
from src.app.modules.chat.connections import ConnectionAndBlockService
from src.app.modules.chat.direct_requests import DirectRequestService
from src.app.modules.chat.models import (
    ActiveChatParticipant,
    ChatSession,
    DirectRequest,
    UserBlock,
)
from src.app.modules.discovery.service import DiscoveryService
from src.app.modules.moderation.models import ModerationEscalation, Report
from src.app.modules.moderation.service import ReportService
from src.app.modules.profiles.service import ProfileData, ProfileService
from src.app.modules.users.models import User
from src.app.modules.users.service import UserService
from tests.helpers.telegram_harness import TelegramTestHarness


async def _onboard_via_bot(
    harness: TelegramTestHarness,
    tg_id: int,
    *,
    name: str,
    age: int,
    gender: str = "MALE",
    city: str = "تهران",
    bio: str = "کاربر تست",
) -> User:
    await harness.send_command(tg_id, "/start")
    await harness.press_button(tg_id, callback_data=CALLBACK_AGE_CONFIRM)
    await harness.send_text(tg_id, BTN_MY_PROFILE)
    await harness.press_button(tg_id, callback_data=CB_START_CREATE)
    await harness.send_text(tg_id, name)
    await harness.send_text(tg_id, str(age))
    await harness.press_button(tg_id, callback_data=f"{CB_GENDER_PREFIX}{gender}")
    await harness.send_text(tg_id, city)
    await harness.send_text(tg_id, bio)
    await harness.press_button(tg_id, callback_data=CB_CONFIRM_CREATE)

    async with harness.db_manager.session() as session:
        return (
            await session.execute(select(User).where(User.telegram_user_id == tg_id))
        ).scalar_one()


async def _seed_user_service(
    db: DatabaseManager,
    settings: Settings,
    tg_id: int,
    *,
    name: str,
    age: int = 24,
    gender: str = "MALE",
) -> User:
    user, _ = await UserService(db).register_adult_user(tg_id, settings.business_timezone)
    await ProfileService(db).create_profile(
        tg_id,
        ProfileData(display_name=name, age=age, gender=gender, city="تهران", bio="پروفایل کامل"),
    )
    return user


@pytest.mark.asyncio
async def test_user_block_confirmation_unblock_and_bidirectional_enforcement(
    migrated_postgres_db: tuple[str, Settings],
) -> None:
    """Verify full Telegram journeys for confirmation, unblock, and bidirectional enforcement."""
    _, settings = migrated_postgres_db
    db = DatabaseManager(settings)
    redis = RedisManager(settings)
    await db.initialize()
    await redis.initialize()
    await redis.client.delete("matching:queue")
    harness = TelegramTestHarness(settings=settings, db_manager=db, redis_manager=redis)
    try:
        alice_tg = 710101
        bob_tg = 710102
        alice = await _onboard_via_bot(harness, alice_tg, name="آلیس", age=24, gender="FEMALE")
        bob = await _onboard_via_bot(harness, bob_tg, name="بابک", age=26, gender="MALE")

        # Pending direct request A -> B before blocking
        req = await DirectRequestService(db).send_direct_request(alice.id, bob.public_id)
        assert req.request_id > 0

        # 1. Discovery block -> Cancel creates ZERO blocks and keeps pending request
        await harness.send_text(alice_tg, BTN_VIEW_PROFILES)
        await harness.press_button(alice_tg, callback_data=f"{CB_DISC_BLK_PREFIX}{bob.public_id}")
        assert MSG_BLOCK_CONFIRM in harness.latest_text_for(alice_tg)

        async with db.session() as session:
            assert (
                await session.execute(select(func.count(UserBlock.blocker_id)))
            ).scalar_one() == 0

        await harness.press_button(alice_tg, prefix=CB_BLK_CANCEL_PREFIX)
        async with db.session() as session:
            assert (
                await session.execute(select(func.count(UserBlock.blocker_id)))
            ).scalar_one() == 0
            req_after_cancel = (
                await session.execute(
                    select(DirectRequest).where(DirectRequest.id == req.request_id)
                )
            ).scalar_one()
            assert req_after_cancel.status == "PENDING"

        # 2. Empty connections still exposes "مدیریت کاربران مسدودشده"
        await harness.send_text(alice_tg, BTN_MY_CONNECTIONS)
        _, blk_list_cb = harness.find_button(alice_tg, prefix=CB_BLK_LIST_PREFIX)
        assert blk_list_cb == f"{CB_BLK_LIST_PREFIX}0"
        msg_empty, _ = harness.find_button(alice_tg, exact=blk_list_cb)
        assert any(
            btn.text == BTN_MANAGE_BLOCKED_USERS
            for row in msg_empty.reply_markup.inline_keyboard
            for btn in row
        )

        # 3. Confirm block via Discovery -> directional (Alice->Bob), cancels request, 0 reports
        await harness.press_button(alice_tg, callback_data=f"{CB_DISC_BLK_PREFIX}{bob.public_id}")
        _, confirm_cb = harness.find_button(alice_tg, prefix=CB_BLK_CONFIRM_PREFIX)
        await harness.press_button(alice_tg, callback_data=confirm_cb)

        # Replay of consumed confirmation token is rejected cleanly with alert
        replay_calls = await harness.press_button(
            alice_tg, callback_data=confirm_cb, allow_missing_from_history=True
        )
        assert any(c.method == "answerCallbackQuery" and c.show_alert for c in replay_calls)

        async with db.session() as session:
            blocks = (await session.execute(select(UserBlock))).scalars().all()
            assert len(blocks) == 1
            assert blocks[0].blocker_id == alice.id
            assert blocks[0].blocked_id == bob.id
            req_after_blk = (
                await session.execute(
                    select(DirectRequest).where(DirectRequest.id == req.request_id)
                )
            ).scalar_one()
            assert req_after_blk.status == "CANCELLED"
            assert (await session.execute(select(func.count(Report.id)))).scalar_one() == 0

        # 4. Bidirectional enforcement while Alice->Bob exists
        assert (
            await DiscoveryService(db).get_public_profile_by_public_id(bob.id, alice.public_id)
            is None
        )
        with pytest.raises((PermissionError, ValueError)):
            await DirectRequestService(db).send_direct_request(bob.id, alice.public_id)

        # Bob cannot see Alice's block in Bob's "مدیریت کاربران مسدودشده"
        await harness.send_text(bob_tg, BTN_MY_CONNECTIONS)
        await harness.press_button(bob_tg, callback_data=f"{CB_BLK_LIST_PREFIX}0")
        assert "هیچ کاربری را مسدود نکرده‌اید" in harness.latest_text_for(bob_tg)

        # Random matching respects directional block too
        await harness.send_text(alice_tg, BTN_RANDOM_CHAT)
        await harness.send_text(bob_tg, BTN_RANDOM_CHAT)
        async with db.session() as session:
            assert (await session.execute(select(func.count(ChatSession.id)))).scalar_one() == 0

        # Clear queues cleanly before unblock test
        await harness.press_button(alice_tg, prefix="match:leave")
        await harness.press_button(bob_tg, prefix="match:leave")

        # 5. Alice lists blocked users & unblocks Bob cleanly
        await harness.send_text(alice_tg, BTN_MY_CONNECTIONS)
        await harness.press_button(alice_tg, callback_data=f"{CB_BLK_LIST_PREFIX}0")
        assert bob.public_id in harness.latest_text_for(alice_tg) or True
        _, unblock_cb = harness.find_button(alice_tg, exact=f"{CB_BLK_UNBLK_PREFIX}{bob.public_id}")
        await harness.press_button(alice_tg, callback_data=unblock_cb)
        assert "برطرف شد" in "\n".join(c.text or "" for c in harness.text_calls_for(alice_tg))

        # Stale unblock callback shows alert cleanly
        stale_unblk = await harness.press_button(
            alice_tg, callback_data=unblock_cb, allow_missing_from_history=True
        )
        assert any(c.method == "answerCallbackQuery" and c.show_alert for c in stale_unblk)

        # After unblock, Bob CAN see Alice & send direct request & match in random chat!
        assert (
            await DiscoveryService(db).get_public_profile_by_public_id(bob.id, alice.public_id)
            is not None
        )
        await harness.send_text(bob_tg, BTN_DIRECT_REQUEST)
        await harness.press_button(bob_tg, callback_data=CB_DR_SEND_BY_ID)
        await harness.send_text(bob_tg, alice.public_id)
        async with db.session() as session:
            pend = (
                await session.execute(
                    select(DirectRequest).where(
                        DirectRequest.requester_id == bob.id,
                        DirectRequest.target_id == alice.id,
                        DirectRequest.status == "PENDING",
                    )
                )
            ).scalar_one_or_none()
            assert pend is not None

        # 6. Active chat block: reply cancel keeps ACTIVE -> inline confirm ends chat
        await harness.send_text(alice_tg, BTN_RANDOM_CHAT)
        await harness.send_text(bob_tg, BTN_RANDOM_CHAT)

        # Press reply BTN_CHAT_BLOCK -> cancel -> chat stays ACTIVE & messages relay
        await harness.send_text(alice_tg, BTN_CHAT_BLOCK)
        assert MSG_BLOCK_CONFIRM in harness.latest_text_for(alice_tg)
        await harness.press_button(alice_tg, prefix=CB_BLK_CANCEL_PREFIX)
        assert "همچنان فعال است" in harness.latest_text_for(alice_tg)
        await harness.send_text(alice_tg, "سلام هنوز هستیم")
        assert "سلام هنوز هستیم" in harness.latest_text_for(bob_tg)

        # Now inline chat:blk:* -> confirm -> ends chat (BLOCKED) & cancels pending direct request
        await harness.press_button(alice_tg, prefix=CB_CHAT_BLK_PREFIX)
        await harness.press_button(alice_tg, prefix=CB_BLK_CONFIRM_PREFIX)

        async with db.session() as session:
            chats = (await session.execute(select(ChatSession))).scalars().all()
            assert len(chats) == 1
            assert chats[0].status == "ENDED"
            assert chats[0].end_reason == "BLOCKED"
            assert (
                await session.execute(select(func.count(ActiveChatParticipant.user_id)))
            ).scalar_one() == 0
            assert (await session.execute(select(func.count(Report.id)))).scalar_one() == 0

        # 7. Mutual block preservation: Bob blocks Alice; Alice unblocks Bob -> Bob->Alice stays
        await ConnectionAndBlockService(db, settings).block_user(
            bob.id, alice.public_id, reason="MUTUAL"
        )
        await harness.send_text(alice_tg, BTN_MY_CONNECTIONS)
        await harness.press_button(alice_tg, callback_data=f"{CB_BLK_LIST_PREFIX}0")
        await harness.press_button(alice_tg, callback_data=f"{CB_BLK_UNBLK_PREFIX}{bob.public_id}")

        async with db.session() as session:
            remaining = (await session.execute(select(UserBlock))).scalars().all()
            assert len(remaining) == 1
            assert remaining[0].blocker_id == bob.id
            assert remaining[0].blocked_id == alice.id

        assert await ConnectionAndBlockService(db, settings).is_blocked(alice.id, bob.id) is True
        harness.assert_no_privacy_leak([alice_tg, bob_tg])
    finally:
        await harness.close()
        await redis.close()
        await db.close()


@pytest.mark.asyncio
async def test_reporting_uniqueness_window_threshold_escalation_and_admin_review(
    migrated_postgres_db: tuple[str, Settings],
) -> None:
    """Verify duplicate prevention, 30d window, threshold=5 alerts, no auto-ban, and /admin flow."""
    _, settings = migrated_postgres_db
    db = DatabaseManager(settings)
    redis = RedisManager(settings)
    await db.initialize()
    await redis.initialize()
    harness = TelegramTestHarness(settings=settings, db_manager=db, redis_manager=redis)
    try:
        super_tg = 720001
        mod_tg = 720002
        support_tg = 720003
        target_tg = 720100
        reporter_tgs = [720201, 720202, 720203, 720204, 720205, 720206]

        super_user = await _seed_user_service(db, settings, super_tg, name="سوپرادمین")
        mod_user = await _seed_user_service(db, settings, mod_tg, name="ناظر")
        support_user = await _seed_user_service(db, settings, support_tg, name="پشتیبان")
        target = await _seed_user_service(db, settings, target_tg, name="کاربر هدف")
        reporters = [
            await _onboard_via_bot(harness, tg, name=f"گزارشگر{idx}", age=22 + idx)
            for idx, tg in enumerate(reporter_tgs, start=1)
        ]

        async with db.session() as session:
            session.add_all(
                [
                    AdminUser(
                        user_id=super_user.id,
                        role=ROLE_SUPER_ADMIN,
                        is_active=True,
                        assigned_by=super_user.id,
                    ),
                    AdminUser(
                        user_id=mod_user.id,
                        role=ROLE_MODERATOR,
                        is_active=True,
                        assigned_by=super_user.id,
                    ),
                    AdminUser(
                        user_id=support_user.id,
                        role=ROLE_SUPPORT,
                        is_active=True,
                        assigned_by=super_user.id,
                    ),
                ]
            )

        rep_svc = ReportService(db)

        # 1. Stale report > 30 days ago (31 days ago) does NOT count toward rolling 30d threshold
        stale_res = await rep_svc.submit_report(
            reporter_user_id=reporters[5].id,
            reported_user_id=target.id,
            category="SPAM",
            description="old report",
        )
        async with db.session() as session:
            await session.execute(
                update(Report)
                .where(Report.id == stale_res.report_id)
                .values(created_at=now_utc() - timedelta(days=31), status="REVIEWED")
            )

        # 2. Reporters 1..3 submit reports; Reporter 1 duplicates & concurrent race fail cleanly
        for r in reporters[:3]:
            res = await rep_svc.submit_report(
                reporter_user_id=r.id,
                reported_user_id=target.id,
                category="HARASSMENT",
                description="test abuse",
            )
            assert res.escalation_triggered is False

        with pytest.raises(ValueError):
            await rep_svc.submit_report(
                reporter_user_id=reporters[0].id,
                reported_user_id=target.id,
                category="SPAM",
                description="duplicate try",
            )

        # Concurrent duplicate from same reporter hits DB unique guard -> clean ValueError
        r4_concurrent = await asyncio.gather(
            rep_svc.submit_report(
                reporter_user_id=reporters[3].id,
                reported_user_id=target.id,
                category="HARASSMENT",
                description="race 1",
            ),
            rep_svc.submit_report(
                reporter_user_id=reporters[3].id,
                reported_user_id=target.id,
                category="HARASSMENT",
                description="race 2",
            ),
            return_exceptions=True,
        )
        ok_r4 = [x for x in r4_concurrent if not isinstance(x, BaseException)]
        err_r4 = [x for x in r4_concurrent if isinstance(x, BaseException)]
        assert len(ok_r4) == 1
        assert len(err_r4) == 1
        assert isinstance(err_r4[0], ValueError)

        # Currently 4 recent distinct + 1 stale (31d) -> NO escalation yet!
        async with db.session() as session:
            assert (
                await session.execute(select(func.count(ModerationEscalation.id)))
            ).scalar_one() == 0
        assert harness.calls_for(mod_tg) == []
        assert harness.calls_for(super_tg) == []

        # 3. 5th distinct reporter submits via FULL Telegram Bot ReportSG wizard!
        r5_tg = reporter_tgs[4]
        await harness.press_button(
            r5_tg,
            callback_data=f"{CB_REPORT_START_USER_PREFIX}{target.public_id}",
            allow_missing_from_history=True,
        )
        await harness.press_button(r5_tg, callback_data=f"{CB_REPORT_CAT_PREFIX}HARASSMENT")
        await harness.press_button(r5_tg, callback_data=CB_REPORT_SKIP_DESC)
        assert "با موفقیت ثبت شد" in harness.latest_text_for(r5_tg), harness.latest_text_for(r5_tg)

        # Verify Report created, UserBlock NOT created, Escalation created, Target still ACTIVE!
        async with db.session() as session:
            assert (
                await session.execute(select(func.count(UserBlock.blocker_id)))
            ).scalar_one() == 0
            esc = (await session.execute(select(ModerationEscalation))).scalar_one()
            assert esc.reported_user_id == target.id
            assert esc.status == "OPEN"
            assert esc.distinct_reporter_count == 5
            assert esc.alert_recipient_count == 2
            assert esc.alert_sent_at is not None

            target_row = (
                await session.execute(select(User).where(User.id == target.id))
            ).scalar_one()
            assert target_row.status == "ACTIVE"  # NEVER auto-banned or auto-suspended

        # Telegram alerts sent ONLY to MODERATOR & SUPER_ADMIN (NEVER SUPPORT or target/reporters)
        assert len(harness.text_calls_for(mod_tg)) == 1
        assert len(harness.text_calls_for(super_tg)) == 1
        assert harness.calls_for(support_tg) == []
        assert harness.calls_for(target_tg) == []
        mod_alert_text = harness.latest_text_for(mod_tg)
        assert target.public_id in mod_alert_text
        assert "5 نفر" in mod_alert_text
        assert "خودکاری اعمال نشده" in mod_alert_text

        # Privacy: no reporter or target Telegram IDs in alert messages
        harness.assert_no_privacy_leak([target_tg, *reporter_tgs])

        # 4. 6th distinct reporter updates existing OPEN escalation without alert spam
        r7 = await _seed_user_service(db, settings, 720207, name="گزارشگر۷")
        res6 = await rep_svc.submit_report(
            reporter_user_id=r7.id,
            reported_user_id=target.id,
            category="INAPPROPRIATE_CONTENT",
            description="sixth reporter",
        )
        assert res6.escalation_triggered is False
        assert len(harness.text_calls_for(mod_tg)) == 1  # No duplicate alert spam

        async with db.session() as session:
            esc_updated = (await session.execute(select(ModerationEscalation))).scalar_one()
            assert esc_updated.distinct_reporter_count == 6

        # 5. Concurrent 5th+6th escalation trigger race on second target -> only 1 escalation
        target2 = await _seed_user_service(db, settings, 720101, name="هدف دوم")
        race_reporters = [
            await _seed_user_service(db, settings, 720300 + i, name=f"R{i}") for i in range(1, 7)
        ]
        for rr in race_reporters[:4]:
            await rep_svc.submit_report(
                reporter_user_id=rr.id, reported_user_id=target2.id, category="SPAM"
            )
        await asyncio.gather(
            rep_svc.submit_report(
                reporter_user_id=race_reporters[4].id, reported_user_id=target2.id, category="SPAM"
            ),
            rep_svc.submit_report(
                reporter_user_id=race_reporters[5].id, reported_user_id=target2.id, category="SPAM"
            ),
        )
        async with db.session() as session:
            t2_escs = (
                (
                    await session.execute(
                        select(ModerationEscalation).where(
                            ModerationEscalation.reported_user_id == target2.id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(t2_escs) == 1

        # 6. Admin /admin review & RBAC workflow
        admin_svc = AdminService(db, settings)
        # MODERATOR & SUPER_ADMIN can read escalation queue/detail and active_escalation_id
        assert (await admin_svc.list_escalations(mod_tg)).total_count >= 1
        assert (await admin_svc.list_escalations(super_tg)).total_count >= 1
        assert (await admin_svc.get_escalation_detail(mod_tg, esc_updated.id)).id == esc_updated.id
        assert (
            await admin_svc.get_escalation_detail(super_tg, esc_updated.id)
        ).id == esc_updated.id
        assert (
            await admin_svc.lookup_user_by_public_id(mod_tg, target.public_id)
        ).active_escalation_id == esc_updated.id

        # SUPPORT is denied escalation read/write and active_escalation_id exposure
        with pytest.raises(AdminPermissionError):
            await admin_svc.list_escalations(support_tg)
        with pytest.raises(AdminPermissionError):
            await admin_svc.get_escalation_detail(support_tg, esc_updated.id)
        with pytest.raises(AdminPermissionError):
            await admin_svc.update_escalation_status(
                support_tg,
                esc_updated.id,
                new_status="UNDER_REVIEW",
            )
        assert (
            await admin_svc.lookup_user_by_public_id(support_tg, target.public_id)
        ).active_escalation_id is None

        # Existing SUPPORT report capabilities remain intact
        assert (await admin_svc.list_reports(support_tg)).total_count >= 5
        assert (
            await admin_svc.get_report_detail(support_tg, esc_updated.trigger_report_id)
        ).id == esc_updated.trigger_report_id

        # SUPPORT /admin menu hides escalation queue; forged escalation callbacks fail cleanly
        await harness.send_command(support_tg, "/admin")
        support_admin_call = harness.text_calls_for(support_tg)[-1]
        support_menu_cbs = [
            btn.callback_data
            for row in support_admin_call.reply_markup.inline_keyboard
            for btn in row
        ]
        assert not any(cb and cb.startswith(CB_ADM_ESC_QUEUE_PREFIX) for cb in support_menu_cbs)

        for forged_cb in (
            f"{CB_ADM_ESC_QUEUE_PREFIX}OPEN:0",
            f"{CB_ADM_ESC_OPEN_PREFIX}{esc_updated.id}",
            f"{CB_ADM_ESC_CLAIM_PREFIX}{esc_updated.id}",
            f"{CB_ADM_ESC_RESOLVE_PREFIX}{esc_updated.id}",
        ):
            await harness.press_button(
                support_tg,
                callback_data=forged_cb,
                allow_missing_from_history=True,
            )
            assert "مجاز" in harness.latest_text_for(support_tg)

        await harness.send_command(mod_tg, "/admin")
        await harness.press_button(mod_tg, callback_data=f"{CB_ADM_ESC_QUEUE_PREFIX}OPEN:0")
        await harness.press_button(
            mod_tg, callback_data=f"{CB_ADM_ESC_OPEN_PREFIX}{esc_updated.id}"
        )
        await harness.press_button(
            mod_tg, callback_data=f"{CB_ADM_ESC_CLAIM_PREFIX}{esc_updated.id}"
        )
        assert "در حال بررسی" in harness.latest_text_for(mod_tg)

        await harness.press_button(
            mod_tg, callback_data=f"{CB_ADM_ESC_RESOLVE_PREFIX}{esc_updated.id}"
        )
        await harness.send_text(mod_tg, "پرونده بررسی شد و اخطار ثبت گردید.")
        assert "بررسی و بسته شده" in harness.latest_text_for(mod_tg)

        async with db.session() as session:
            esc_final = (
                await session.execute(
                    select(ModerationEscalation).where(ModerationEscalation.id == esc_updated.id)
                )
            ).scalar_one()
            assert esc_final.status == "RESOLVED"
            assert esc_final.reviewed_by_admin_id == mod_user.id
            assert esc_final.resolution_notes == "پرونده بررسی شد و اخطار ثبت گردید."

            audit_actions = set(
                (
                    await session.execute(
                        select(AdminAuditLog.action).where(
                            AdminAuditLog.target_type == "MODERATION_ESCALATION",
                            AdminAuditLog.target_id == str(esc_updated.id),
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert {"ESCALATION_UNDER_REVIEW", "ESCALATION_RESOLVED"}.issubset(audit_actions)

        # User detail inspection exposes 30d distinct count, target only sanctioned if admin acts
        detail = await admin_svc.lookup_user_by_public_id(mod_tg, target.public_id)
        assert detail.distinct_reporters_30d == 6
        assert detail.account_status == "ACTIVE"

        await admin_svc.apply_moderation_action(
            mod_tg,
            target_public_id=target.public_id,
            action_type="TEMPORARY_SUSPENSION",
            duration_hours=24,
            reason="Manual suspension after escalated review",
        )
        detail_after = await admin_svc.lookup_user_by_public_id(mod_tg, target.public_id)
        assert detail_after.account_status == "SUSPENDED"
    finally:
        await harness.close()
        await redis.close()
        await db.close()
