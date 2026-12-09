"""User reporting and evidence-hold metadata preservation domain service."""

import hashlib
import logging
import uuid
from datetime import timedelta

from sqlalchemy import desc, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.infrastructure.database.base import now_utc
from src.app.infrastructure.database.session import DatabaseManager
from src.app.modules.admin.models import AdminUser
from src.app.modules.admin.rbac import MODERATOR_CONTROL_ROLES
from src.app.modules.chat.models import (
    ActiveChatParticipant,
    ChatMessage,
    ChatSession,
    MessageEvidenceHold,
)
from src.app.modules.moderation.enforcement import as_utc, reconcile_user_suspension_in_session
from src.app.modules.moderation.models import ModerationEscalation, Report
from src.app.modules.moderation.schemas import (
    MAX_REPORT_DESCRIPTION_LENGTH,
    REPORT_CATEGORIES,
    REPORT_ESCALATION_THRESHOLD,
    REPORT_ESCALATION_WINDOW_DAYS,
    REPORT_EVIDENCE_MESSAGE_LIMIT,
    ReportSubmissionResult,
)
from src.app.modules.users.models import User

logger = logging.getLogger(__name__)


def validate_report_category(category: str) -> str:
    """Validate and normalize report category against DB constraint."""
    norm = category.strip().upper()
    if norm not in REPORT_CATEGORIES:
        raise ValueError("دسته‌بندی گزارش تخلف نامعتبر است.")
    return norm


def validate_report_description(description: str | None) -> str | None:
    """Sanitize optional user-supplied report explanation."""
    if description is None:
        return None
    cleaned = description.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_REPORT_DESCRIPTION_LENGTH:
        raise ValueError(
            f"توضیحات گزارش نمی‌تواند بیش از {MAX_REPORT_DESCRIPTION_LENGTH} کاراکتر باشد."
        )
    return cleaned


class ReportService:
    """Manages user abuse report submission, duplicate prevention, and escalation alerts."""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self._db_manager = db_manager

    async def submit_report(
        self,
        *,
        reporter_user_id: int,
        category: str,
        reported_public_id: str | None = None,
        reported_user_id: int | None = None,
        chat_session_id: uuid.UUID | None = None,
        reported_message_id: int | None = None,
        description: str | None = None,
    ) -> ReportSubmissionResult:
        """Create a PENDING report with duplicate protection, evidence holds, and escalation check.

        Never stores plaintext message bodies and never auto-bans/auto-suspends targets.
        """
        norm_category = validate_report_category(category)
        clean_desc = validate_report_description(description)
        utc_now = now_utc()

        error_to_raise: Exception | None = None
        report_result: ReportSubmissionResult | None = None

        async with self._db_manager.session() as session:
            reporter = (
                await session.execute(select(User).where(User.id == reporter_user_id))
            ).scalar_one_or_none()
            if reporter is None:
                raise PermissionError("حساب کاربری گزارش‌دهنده یافت نشد.")
            await reconcile_user_suspension_in_session(session, reporter, utc_now=utc_now)
            if reporter.status != "ACTIVE" or not reporter.age_18_plus_declared:
                error_to_raise = PermissionError(
                    "فقط کاربران فعال و تأییدشده مجاز به ثبت گزارش هستند."
                )
            else:
                target: User | None = None
                if reported_user_id is not None:
                    target = (
                        await session.execute(
                            select(User).where(
                                User.id == reported_user_id,
                                User.status != "DELETED",
                            )
                        )
                    ).scalar_one_or_none()
                elif reported_public_id and reported_public_id.strip():
                    target = (
                        await session.execute(
                            select(User).where(
                                User.public_id == reported_public_id.strip(),
                                User.status != "DELETED",
                            )
                        )
                    ).scalar_one_or_none()
                else:
                    error_to_raise = ValueError("شناسه کاربر گزارش‌شده مشخص نشده است.")

                if error_to_raise is None:
                    if target is None:
                        error_to_raise = LookupError("کاربر مورد نظر یافت نشد.")
                    elif target.id == reporter.id:
                        error_to_raise = ValueError("امکان ثبت گزارش علیه خودتان وجود ندارد.")

                resolved_chat_id = chat_session_id
                resolved_msg: ChatMessage | None = None

                if error_to_raise is None and reported_message_id is not None:
                    assert target is not None
                    resolved_msg = (
                        await session.execute(
                            select(ChatMessage).where(ChatMessage.id == reported_message_id)
                        )
                    ).scalar_one_or_none()
                    if resolved_msg is None:
                        error_to_raise = LookupError("پیام مورد نظر برای گزارش یافت نشد.")
                    elif resolved_chat_id is not None and resolved_msg.chat_id != resolved_chat_id:
                        error_to_raise = ValueError("پیام انتخاب‌شده متعلق به این جلسه گفتگو نیست.")
                    else:
                        resolved_chat_id = resolved_msg.chat_id
                        if {resolved_msg.sender_id, resolved_msg.recipient_id} != {
                            reporter.id,
                            target.id,
                        }:
                            error_to_raise = PermissionError(
                                "شما مجاز به گزارش پیام متعلق به گفتگوی دیگران نیستید."
                            )

                if error_to_raise is None and resolved_chat_id is not None:
                    assert target is not None
                    chat = (
                        await session.execute(
                            select(ChatSession).where(ChatSession.id == resolved_chat_id)
                        )
                    ).scalar_one_or_none()
                    if chat is None:
                        error_to_raise = LookupError("جلسه گفتگوی مورد نظر یافت نشد.")
                    elif {chat.participant_one_id, chat.participant_two_id} != {
                        reporter.id,
                        target.id,
                    }:
                        error_to_raise = PermissionError("شما عضو این جلسه گفتگو نیستید.")

                if error_to_raise is None:
                    assert target is not None
                    try:
                        await self._check_duplicate_or_flood(
                            session,
                            reporter_id=reporter.id,
                            reported_user_id=target.id,
                            chat_session_id=resolved_chat_id,
                            utc_now=utc_now,
                        )
                    except (ValueError, RuntimeError) as exc:
                        error_to_raise = exc

                if error_to_raise is None:
                    assert target is not None
                    report = Report(
                        reporter_id=reporter.id,
                        reported_user_id=target.id,
                        chat_session_id=resolved_chat_id,
                        reported_message_id=resolved_msg.id if resolved_msg is not None else None,
                        category=norm_category,
                        description=clean_desc,
                        status="PENDING",
                        created_at=utc_now,
                    )
                    try:
                        async with session.begin_nested():
                            session.add(report)
                            await session.flush()
                    except IntegrityError:
                        error_to_raise = ValueError(
                            "امکان ثبت گزارش تکراری برای این کاربر وجود ندارد."
                        )
                    else:
                        await session.refresh(report)

                        holds_created = 0
                        if resolved_chat_id is not None:
                            holds_created = await self._create_user_report_evidence_holds(
                                session,
                                report=report,
                                chat_session_id=resolved_chat_id,
                                reported_user_id=target.id,
                                specific_message=resolved_msg,
                                utc_now=utc_now,
                            )

                        (
                            escalation_triggered,
                            escalation_id,
                            distinct_reporters_30d,
                            admin_telegram_ids,
                        ) = await self._evaluate_threshold_escalation_in_session(
                            session,
                            target_user_id=target.id,
                            trigger_report_id=report.id,
                            utc_now=utc_now,
                        )

                        reporter.last_activity_at = utc_now
                        await session.flush()

                        logger.info(
                            "Submitted report_id=%s reporter=%s target=%s category=%s holds=%s "
                            "distinct_30d=%s escalation_triggered=%s escalation_id=%s",
                            report.id,
                            reporter.id,
                            target.id,
                            norm_category,
                            holds_created,
                            distinct_reporters_30d,
                            escalation_triggered,
                            escalation_id,
                        )

                        report_result = ReportSubmissionResult(
                            report_id=report.id,
                            status=report.status,
                            category=report.category,
                            reported_public_id=target.public_id,
                            chat_session_id=report.chat_session_id,
                            evidence_holds_created=holds_created,
                            created_at=as_utc(report.created_at),
                            escalation_triggered=escalation_triggered,
                            escalation_id=escalation_id,
                            distinct_reporters_30d=distinct_reporters_30d,
                            escalation_admin_telegram_ids=admin_telegram_ids,
                        )

        if error_to_raise is not None:
            raise error_to_raise
        assert report_result is not None
        return report_result

    async def record_escalation_alert_delivery(
        self,
        escalation_id: int,
        *,
        recipient_count: int,
    ) -> None:
        """Persist when threshold alert notifications were dispatched to admins."""
        utc_now = now_utc()
        async with self._db_manager.session() as session:
            esc = (
                await session.execute(
                    select(ModerationEscalation).where(ModerationEscalation.id == escalation_id)
                )
            ).scalar_one_or_none()
            if esc is not None:
                esc.alert_sent_at = utc_now
                esc.alert_recipient_count = max(0, recipient_count)
                esc.updated_at = utc_now
                await session.flush()

    async def submit_active_chat_report(
        self,
        *,
        reporter_user_id: int,
        chat_session_id: uuid.UUID | None,
        category: str,
        description: str | None = None,
    ) -> ReportSubmissionResult:
        """Resolve current or specified chat partner safely and submit a chat report."""
        async with self._db_manager.session() as session:
            target_chat_id = chat_session_id
            if target_chat_id is None:
                part = (
                    await session.execute(
                        select(ActiveChatParticipant).where(
                            ActiveChatParticipant.user_id == reporter_user_id
                        )
                    )
                ).scalar_one_or_none()
                if part is None:
                    raise LookupError("گفتگوی فعالی برای ثبت گزارش یافت نشد.")
                target_chat_id = part.chat_id

            chat = (
                await session.execute(select(ChatSession).where(ChatSession.id == target_chat_id))
            ).scalar_one_or_none()
            if chat is None:
                raise LookupError("جلسه گفتگوی مورد نظر یافت نشد.")

            if chat.participant_one_id == reporter_user_id:
                partner_id = chat.participant_two_id
            elif chat.participant_two_id == reporter_user_id:
                partner_id = chat.participant_one_id
            else:
                raise PermissionError("شما عضو این جلسه گفتگو نیستید.")

        return await self.submit_report(
            reporter_user_id=reporter_user_id,
            reported_user_id=partner_id,
            chat_session_id=target_chat_id,
            category=category,
            description=description,
        )

    @staticmethod
    async def _check_duplicate_or_flood(
        session: AsyncSession,
        *,
        reporter_id: int,
        reported_user_id: int,
        chat_session_id: uuid.UUID | None,
        utc_now,
    ) -> None:
        # 1. One active PENDING report per (reporter, target) pair across all contexts
        pending_stmt = select(Report.id).where(
            Report.reporter_id == reporter_id,
            Report.reported_user_id == reported_user_id,
            Report.status == "PENDING",
        )
        if (await session.execute(pending_stmt.limit(1))).scalar_one_or_none() is not None:
            raise ValueError("گزارش قبلی شما برای این کاربر همچنان در صف بررسی است.")

        # 2. Never allow duplicate reports for the same chat session
        if chat_session_id is not None:
            chat_stmt = select(Report.id).where(
                Report.reporter_id == reporter_id,
                Report.reported_user_id == reported_user_id,
                Report.chat_session_id == chat_session_id,
            )
            if (await session.execute(chat_stmt.limit(1))).scalar_one_or_none() is not None:
                raise ValueError("شما قبلاً برای این گفتگو علیه این کاربر گزارش ثبت کرده‌اید.")

        # 3. Rolling 30-day duplicate guard preventing inflated distinct/repeated reporting
        window_cutoff = utc_now - timedelta(days=REPORT_ESCALATION_WINDOW_DAYS)
        recent_stmt = select(Report.id).where(
            Report.reporter_id == reporter_id,
            Report.reported_user_id == reported_user_id,
            Report.created_at >= window_cutoff,
        )
        if (await session.execute(recent_stmt.limit(1))).scalar_one_or_none() is not None:
            raise ValueError(
                "شما در ۳۰ روز گذشته گزارشی علیه این کاربر ثبت کرده‌اید و "
                "امکان ثبت گزارش تکراری وجود ندارد."
            )

    @staticmethod
    async def _evaluate_threshold_escalation_in_session(
        session: AsyncSession,
        *,
        target_user_id: int,
        trigger_report_id: int,
        utc_now,
    ) -> tuple[bool, int | None, int, tuple[int, ...]]:
        """Evaluate rolling 30d distinct-reporter threshold and create an escalation once."""
        window_cutoff = utc_now - timedelta(days=REPORT_ESCALATION_WINDOW_DAYS)
        rolling_distinct = int(
            (
                await session.execute(
                    select(func.count(func.distinct(Report.reporter_id))).where(
                        Report.reported_user_id == target_user_id,
                        Report.created_at >= window_cutoff,
                    )
                )
            ).scalar_one()
        )

        # If an active escalation already exists (OPEN or UNDER_REVIEW), update count silently
        active_esc = (
            await session.execute(
                select(ModerationEscalation)
                .where(
                    ModerationEscalation.reported_user_id == target_user_id,
                    ModerationEscalation.status.in_(("OPEN", "UNDER_REVIEW")),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if active_esc is not None:
            active_esc.distinct_reporter_count = max(
                active_esc.distinct_reporter_count,
                rolling_distinct,
                REPORT_ESCALATION_THRESHOLD,
            )
            active_esc.window_start_at = window_cutoff
            active_esc.window_end_at = utc_now
            active_esc.updated_at = utc_now
            await session.flush()
            return False, active_esc.id, rolling_distinct, ()

        # Respect any recently resolved escalation so prior resolved wave doesn't double-fire
        last_resolved = (
            await session.execute(
                select(ModerationEscalation)
                .where(
                    ModerationEscalation.reported_user_id == target_user_id,
                    ModerationEscalation.status == "RESOLVED",
                )
                .order_by(desc(ModerationEscalation.reviewed_at), desc(ModerationEscalation.id))
                .limit(1)
            )
        ).scalar_one_or_none()

        effective_cutoff = window_cutoff
        if last_resolved is not None and last_resolved.reviewed_at is not None:
            resolved_ts = as_utc(last_resolved.reviewed_at)
            if resolved_ts > effective_cutoff:
                effective_cutoff = resolved_ts

        distinct_since_cutoff = int(
            (
                await session.execute(
                    select(func.count(func.distinct(Report.reporter_id))).where(
                        Report.reported_user_id == target_user_id,
                        Report.created_at >= effective_cutoff,
                    )
                )
            ).scalar_one()
        )
        if distinct_since_cutoff < REPORT_ESCALATION_THRESHOLD:
            return False, None, rolling_distinct, ()

        dialect_name = session.bind.dialect.name if session.bind is not None else ""
        created_escalation_id: int | None = None
        if dialect_name == "postgresql":
            stmt = (
                pg_insert(ModerationEscalation)
                .values(
                    reported_user_id=target_user_id,
                    trigger_report_id=trigger_report_id,
                    distinct_reporter_count=distinct_since_cutoff,
                    window_days=REPORT_ESCALATION_WINDOW_DAYS,
                    window_start_at=effective_cutoff,
                    window_end_at=utc_now,
                    status="OPEN",
                    alert_recipient_count=0,
                    created_at=utc_now,
                    updated_at=utc_now,
                )
                .on_conflict_do_nothing(
                    index_elements=["reported_user_id"],
                    index_where=text("status IN ('OPEN', 'UNDER_REVIEW')"),
                )
                .returning(ModerationEscalation.id)
            )
            created_escalation_id = (await session.execute(stmt)).scalar_one_or_none()
        else:
            esc = ModerationEscalation(
                reported_user_id=target_user_id,
                trigger_report_id=trigger_report_id,
                distinct_reporter_count=distinct_since_cutoff,
                window_days=REPORT_ESCALATION_WINDOW_DAYS,
                window_start_at=effective_cutoff,
                window_end_at=utc_now,
                status="OPEN",
                alert_recipient_count=0,
                created_at=utc_now,
                updated_at=utc_now,
            )
            try:
                async with session.begin_nested():
                    session.add(esc)
                    await session.flush()
                created_escalation_id = esc.id
            except IntegrityError:
                created_escalation_id = None

        if created_escalation_id is None:
            existing_after_race = (
                await session.execute(
                    select(ModerationEscalation.id).where(
                        ModerationEscalation.reported_user_id == target_user_id,
                        ModerationEscalation.status.in_(("OPEN", "UNDER_REVIEW")),
                    )
                )
            ).scalar_one_or_none()
            return False, existing_after_race, rolling_distinct, ()

        admin_tg_rows = (
            await session.execute(
                select(User.telegram_user_id)
                .join(AdminUser, AdminUser.user_id == User.id)
                .where(
                    AdminUser.is_active.is_(True),
                    AdminUser.role.in_(tuple(MODERATOR_CONTROL_ROLES)),
                    User.status == "ACTIVE",
                )
                .order_by(AdminUser.user_id.asc())
            )
        ).all()
        admin_telegram_ids = tuple(int(row[0]) for row in admin_tg_rows)

        return True, created_escalation_id, distinct_since_cutoff, admin_telegram_ids

    @staticmethod
    async def _create_user_report_evidence_holds(
        session: AsyncSession,
        *,
        report: Report,
        chat_session_id: uuid.UUID,
        reported_user_id: int,
        specific_message: ChatMessage | None,
        utc_now,
    ) -> int:
        messages: list[ChatMessage] = []
        if specific_message is not None:
            messages = [specific_message]
        else:
            stmt = (
                select(ChatMessage)
                .where(
                    ChatMessage.chat_id == chat_session_id,
                    ChatMessage.sender_id == reported_user_id,
                )
                .order_by(desc(ChatMessage.created_at), desc(ChatMessage.id))
                .limit(REPORT_EVIDENCE_MESSAGE_LIMIT)
            )
            messages = list((await session.execute(stmt)).scalars().all())
            if not messages:
                # Fall back to latest session messages if reported user sent none yet
                fallback_stmt = (
                    select(ChatMessage)
                    .where(ChatMessage.chat_id == chat_session_id)
                    .order_by(desc(ChatMessage.created_at), desc(ChatMessage.id))
                    .limit(REPORT_EVIDENCE_MESSAGE_LIMIT)
                )
                messages = list((await session.execute(fallback_stmt)).scalars().all())

        created = 0
        hold_reason = f"User report ({report.category}) metadata preservation"
        for msg in messages:
            if not msg.content_hash:
                continue
            session.add(
                MessageEvidenceHold(
                    message_id=msg.id,
                    chat_session_id=chat_session_id,
                    message_content_hash=msg.content_hash,
                    report_id=report.id,
                    legal_reference_id=None,
                    hold_type="USER_REPORT",
                    status="ACTIVE",
                    reason=hold_reason,
                    created_by_admin_id=None,
                    created_by_system_actor="REPORT_SYSTEM",
                    created_at=utc_now,
                )
            )
            created += 1

        if created == 0:
            # Always record metadata-only evidence hold linking report to session
            session_hash = hashlib.sha256(
                f"report:{report.id}:session:{chat_session_id}".encode()
            ).hexdigest()
            session.add(
                MessageEvidenceHold(
                    message_id=None,
                    chat_session_id=chat_session_id,
                    message_content_hash=session_hash,
                    report_id=report.id,
                    legal_reference_id=None,
                    hold_type="USER_REPORT",
                    status="ACTIVE",
                    reason=hold_reason,
                    created_by_admin_id=None,
                    created_by_system_actor="REPORT_SYSTEM",
                    created_at=utc_now,
                )
            )
            created = 1

        await session.flush()
        return created
