"""Anonymous chat session, message relay metadata persistence, and termination service."""

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import selectinload

from src.app.config.settings import Settings, get_settings
from src.app.infrastructure.database.base import now_utc
from src.app.infrastructure.database.session import DatabaseManager
from src.app.modules.admin.config_service import (
    get_effective_message_retention_days_in_session,
    get_effective_video_size_limit_in_session,
)
from src.app.modules.chat.connections import has_bidirectional_block
from src.app.modules.chat.content_filter import validate_message_text
from src.app.modules.chat.models import ActiveChatParticipant, ChatMessage, ChatSession
from src.app.modules.discovery.schemas import PublicProfileDTO
from src.app.modules.moderation.enforcement import (
    has_active_chat_restriction_in_session,
    reconcile_user_suspension_in_session,
)
from src.app.modules.users.models import User
from src.app.modules.wallet.settlement import ChatSettlementService

logger = logging.getLogger(__name__)

# Strict database-enforced ceilings (< 10 MiB for video, <= 30 days retention)
VIDEO_SIZE_LIMIT_BYTES = 10 * 1024 * 1024  # 10,485,760 bytes
MESSAGE_RETENTION_DAYS = 30
SUPPORTED_MESSAGE_TYPES = frozenset({"TEXT", "PHOTO", "VOICE", "VIDEO", "STICKER", "ANIMATION"})
VALID_END_REASONS = frozenset(
    {"USER_LEFT", "PARTNER_LEFT", "BLOCKED", "REPORTED", "TIMEOUT_INACTIVE"}
)


@dataclass(frozen=True)
class ActiveChatInfo:
    """Summary of the current active chat for a participant."""

    chat_id: uuid.UUID
    chat_type: str
    own_user_id: int
    own_telegram_id: int
    partner_user_id: int
    partner_telegram_id: int
    partner_profile: PublicProfileDTO


@dataclass(frozen=True)
class RelayMessageResult:
    """Validated message metadata and internal routing info for Telegram delivery."""

    message_id: int
    chat_id: uuid.UUID
    recipient_telegram_id: int
    message_type: str
    text: str | None = None
    telegram_file_id: str | None = None
    caption: str | None = None
    sender_first_message_flag_set: bool = False
    both_participants_sent: bool = False


@dataclass(frozen=True)
class EndChatResult:
    """Outcome of terminating an active chat session."""

    chat_id: uuid.UUID
    end_reason: str
    actor_user_id: int
    actor_telegram_id: int
    partner_user_id: int
    partner_telegram_id: int


def _user_to_public_dto(user: User) -> PublicProfileDTO:
    assert user.profile is not None
    return PublicProfileDTO(
        user_id=user.id,
        public_id=user.public_id,
        display_name=user.profile.display_name,
        age=user.profile.age,
        gender=user.profile.gender,
        city=user.profile.city,
        bio=user.profile.bio,
        last_activity_at=user.last_activity_at,
        in_active_chat=True,
    )


class ChatService:
    """Manages active anonymous chats, message metadata persistence, and session ending."""

    def __init__(self, db_manager: DatabaseManager, settings: Settings | None = None) -> None:
        self._db_manager = db_manager
        self._settings = settings or get_settings()

    async def get_active_chat_by_user_id(self, user_id: int) -> ActiveChatInfo | None:
        """Return active chat metadata for user_id if currently in an active chat."""
        async with self._db_manager.session() as session:
            part = (
                await session.execute(
                    select(ActiveChatParticipant).where(ActiveChatParticipant.user_id == user_id)
                )
            ).scalar_one_or_none()
            if part is None:
                return None

            chat = (
                await session.execute(
                    select(ChatSession).where(
                        ChatSession.id == part.chat_id,
                        ChatSession.status == "ACTIVE",
                    )
                )
            ).scalar_one_or_none()
            if chat is None:
                return None

            partner_id = (
                chat.participant_two_id
                if chat.participant_one_id == user_id
                else chat.participant_one_id
            )
            users_res = await session.execute(
                select(User)
                .options(selectinload(User.profile))
                .where(User.id.in_([user_id, partner_id]))
            )
            users_map = {u.id: u for u in users_res.scalars().all()}
            own_user = users_map.get(user_id)
            partner_user = users_map.get(partner_id)
            if own_user is None or partner_user is None or partner_user.profile is None:
                return None

            return ActiveChatInfo(
                chat_id=chat.id,
                chat_type=chat.chat_type,
                own_user_id=own_user.id,
                own_telegram_id=own_user.telegram_user_id,
                partner_user_id=partner_user.id,
                partner_telegram_id=partner_user.telegram_user_id,
                partner_profile=_user_to_public_dto(partner_user),
            )

    async def get_effective_video_size_limit(self) -> int:
        """Return effective video size limit in bytes honoring DB config and hard 10 MiB cap."""
        async with self._db_manager.session() as session:
            return await get_effective_video_size_limit_in_session(session)

    async def get_active_chat_by_telegram_id(self, telegram_user_id: int) -> ActiveChatInfo | None:
        """Return active chat metadata for telegram_user_id if currently in an active chat."""
        async with self._db_manager.session() as session:
            user = (
                await session.execute(
                    select(User).where(
                        User.telegram_user_id == telegram_user_id,
                        User.status != "DELETED",
                    )
                )
            ).scalar_one_or_none()
            if user is None:
                return None
            await reconcile_user_suspension_in_session(session, user)
            if user.status != "ACTIVE":
                return None
            uid = user.id

        return await self.get_active_chat_by_user_id(uid)

    async def prepare_and_record_message(
        self,
        *,
        sender_user_id: int,
        message_type: str,
        text_content: str | None = None,
        telegram_file_id: str | None = None,
        file_size_bytes: int | None = None,
        duration_seconds: int | None = None,
        caption: str | None = None,
    ) -> RelayMessageResult:
        """Validate message safety & size limits, record metadata, and update participation flags.

        Explicitly leaves chat_sessions.is_charged unchanged (False) per TASK007 wallet boundary.
        Never stores plaintext message body in database or logs.
        """
        norm_type = message_type.upper()
        if norm_type not in SUPPORTED_MESSAGE_TYPES:
            raise ValueError(
                "این نوع پیام در گفتگوی ناشناس پشتیبانی نمی‌شود. "
                "لطفاً پیام متنی، عکس، ویدیو (کمتر از ۱۰ مگابایت)، "
                "پیام صوتی، استیکر یا گیف ارسال کنید."
            )

        if norm_type == "TEXT":
            if not text_content or not text_content.strip():
                raise ValueError("متن پیام نمی‌تواند خالی باشد.")
            filter_res = validate_message_text(text_content)
            if not filter_res.allowed:
                raise PermissionError(filter_res.reason_persian or "محتوای پیام مجاز نیست.")
            hash_source = text_content
        else:
            if not telegram_file_id:
                raise ValueError("شناسه فایل تلگرام نامعتبر است.")
            if norm_type == "VIDEO":
                if file_size_bytes is None or file_size_bytes >= VIDEO_SIZE_LIMIT_BYTES:
                    raise ValueError(
                        "حجم ویدیو باید کمتر از ۱۰ مگابایت باشد. "
                        "ویدیوهای ۱۰ مگابایت یا بیشتر مجاز نیستند."
                    )
            if caption:
                caption_filter = validate_message_text(caption)
                if not caption_filter.allowed:
                    raise PermissionError(
                        caption_filter.reason_persian or "متن همراه فایل مجاز نیست."
                    )
            hash_source = caption or telegram_file_id

        content_hash = hashlib.sha256(hash_source.encode("utf-8")).hexdigest()
        utc_now = now_utc()

        error_to_raise: Exception | None = None
        result: RelayMessageResult | None = None

        async with self._db_manager.session() as session:
            if norm_type == "VIDEO":
                effective_video_limit = await get_effective_video_size_limit_in_session(session)
                if file_size_bytes is None or file_size_bytes >= effective_video_limit:
                    if effective_video_limit == VIDEO_SIZE_LIMIT_BYTES:
                        raise ValueError(
                            "حجم ویدیو باید کمتر از ۱۰ مگابایت باشد. "
                            "ویدیوهای ۱۰ مگابایت یا بیشتر مجاز نیستند."
                        )
                    mb_limit = effective_video_limit / (1024 * 1024)
                    raise ValueError(
                        f"حجم ویدیو از سقف مجاز فعلی ({mb_limit:.1f} مگابایت / "
                        f"{effective_video_limit} بایت) بیشتر است."
                    )

            retention_days = await get_effective_message_retention_days_in_session(session)
            expires_at = utc_now + timedelta(days=retention_days)
            part = (
                await session.execute(
                    select(ActiveChatParticipant).where(
                        ActiveChatParticipant.user_id == sender_user_id
                    )
                )
            ).scalar_one_or_none()
            if part is None:
                raise LookupError("شما در حال حاضر در هیچ گفتگوی فعالی حضور ندارید.")

            chat = (
                await session.execute(
                    select(ChatSession).where(ChatSession.id == part.chat_id).with_for_update()
                )
            ).scalar_one_or_none()
            if chat is None or chat.status != "ACTIVE":
                await session.execute(
                    delete(ActiveChatParticipant).where(
                        ActiveChatParticipant.chat_id == part.chat_id
                    )
                )
                await session.flush()
                error_to_raise = LookupError("این گفتگو دیگر فعال نیست.")
            else:
                if sender_user_id == chat.participant_one_id:
                    recipient_id = chat.participant_two_id
                    sender_is_p1 = True
                elif sender_user_id == chat.participant_two_id:
                    recipient_id = chat.participant_one_id
                    sender_is_p1 = False
                else:
                    raise PermissionError("شما عضو این گفتگو نیستید.")

                users_res = await session.execute(
                    select(User).where(User.id.in_([sender_user_id, recipient_id]))
                )
                users_map = {u.id: u for u in users_res.scalars().all()}
                sender_user = users_map.get(sender_user_id)
                recipient_user = users_map.get(recipient_id)

                if sender_user is not None:
                    await reconcile_user_suspension_in_session(
                        session, sender_user, utc_now=utc_now
                    )
                if recipient_user is not None:
                    await reconcile_user_suspension_in_session(
                        session, recipient_user, utc_now=utc_now
                    )

                sender_restricted = (
                    sender_user is not None
                    and await has_active_chat_restriction_in_session(
                        session, sender_user.id, utc_now=utc_now
                    )
                )
                recipient_restricted = (
                    recipient_user is not None
                    and await has_active_chat_restriction_in_session(
                        session, recipient_user.id, utc_now=utc_now
                    )
                )

                if (
                    sender_user is None
                    or recipient_user is None
                    or sender_user.status != "ACTIVE"
                    or recipient_user.status != "ACTIVE"
                    or sender_restricted
                    or recipient_restricted
                ):
                    chat.status = "ENDED"
                    chat.end_reason = (
                        "REPORTED"
                        if (sender_restricted or recipient_restricted)
                        else "PARTNER_LEFT"
                    )
                    chat.ended_at = utc_now
                    await session.execute(
                        delete(ActiveChatParticipant).where(
                            ActiveChatParticipant.chat_id == chat.id
                        )
                    )
                    if (
                        chat.participant_one_sent_msg
                        and chat.participant_two_sent_msg
                        and not chat.is_charged
                    ):
                        await ChatSettlementService(
                            self._db_manager, self._settings
                        ).settle_chat_in_session(session, chat, utc_now=utc_now)
                    await session.flush()
                    if sender_user is None or sender_user.status != "ACTIVE" or sender_restricted:
                        error_to_raise = PermissionError("دسترسی گفتگوی شما محدود شده است.")
                    else:
                        error_to_raise = RuntimeError(
                            "حساب کاربری طرف مقابل غیرفعال است و گفتگو پایان یافت."
                        )
                elif await has_bidirectional_block(session, sender_user_id, recipient_id):
                    chat.status = "ENDED"
                    chat.end_reason = "BLOCKED"
                    chat.ended_at = utc_now
                    await session.execute(
                        delete(ActiveChatParticipant).where(
                            ActiveChatParticipant.chat_id == chat.id
                        )
                    )
                    if (
                        chat.participant_one_sent_msg
                        and chat.participant_two_sent_msg
                        and not chat.is_charged
                    ):
                        await ChatSettlementService(
                            self._db_manager, self._settings
                        ).settle_chat_in_session(session, chat, utc_now=utc_now)
                    await session.flush()
                    error_to_raise = PermissionError(
                        "به دلیل مسدودسازی، این گفتگو پایان یافته است."
                    )
                else:
                    msg_record = ChatMessage(
                        chat_id=chat.id,
                        sender_id=sender_user_id,
                        recipient_id=recipient_id,
                        message_type=norm_type,
                        content_hash=content_hash,
                        telegram_file_id=telegram_file_id,
                        file_size_bytes=file_size_bytes,
                        duration_seconds=duration_seconds,
                        created_at=utc_now,
                        expires_at=expires_at,
                    )
                    session.add(msg_record)

                    sender_first_flag_set = False
                    if sender_is_p1 and not chat.participant_one_sent_msg:
                        chat.participant_one_sent_msg = True
                        sender_first_flag_set = True
                    elif not sender_is_p1 and not chat.participant_two_sent_msg:
                        chat.participant_two_sent_msg = True
                        sender_first_flag_set = True

                    both_sent = bool(
                        chat.participant_one_sent_msg and chat.participant_two_sent_msg
                    )

                    # Settlement executes after Telegram delivery succeeds (or on chat end)
                    sender_user.last_activity_at = utc_now

                    await session.flush()
                    await session.refresh(msg_record)

                    result = RelayMessageResult(
                        message_id=msg_record.id,
                        chat_id=chat.id,
                        recipient_telegram_id=recipient_user.telegram_user_id,
                        message_type=norm_type,
                        text=text_content,
                        telegram_file_id=telegram_file_id,
                        caption=caption,
                        sender_first_message_flag_set=sender_first_flag_set,
                        both_participants_sent=both_sent,
                    )

        if error_to_raise is not None:
            raise error_to_raise
        assert result is not None
        return result

    async def revert_first_message_flag(self, chat_id: uuid.UUID, sender_user_id: int) -> None:
        """Revert sender's first-message flag if Telegram delivery of that message failed."""
        async with self._db_manager.session() as session:
            chat = (
                await session.execute(
                    select(ChatSession).where(ChatSession.id == chat_id).with_for_update()
                )
            ).scalar_one_or_none()
            if chat is None or chat.is_charged:
                return
            if sender_user_id == chat.participant_one_id:
                chat.participant_one_sent_msg = False
            elif sender_user_id == chat.participant_two_id:
                chat.participant_two_sent_msg = False
            await session.flush()

    async def end_chat(
        self,
        actor_user_id: int,
        *,
        expected_chat_id: uuid.UUID | None = None,
        reason: str = "USER_LEFT",
    ) -> EndChatResult | None:
        """Atomically terminate the active chat for actor_user_id and clear both active rows."""
        clean_reason = reason if reason in VALID_END_REASONS else "USER_LEFT"
        utc_now = now_utc()

        async with self._db_manager.session() as session:
            part = (
                await session.execute(
                    select(ActiveChatParticipant).where(
                        ActiveChatParticipant.user_id == actor_user_id
                    )
                )
            ).scalar_one_or_none()
            if part is None:
                return None

            if expected_chat_id is not None and part.chat_id != expected_chat_id:
                return None

            chat = (
                await session.execute(
                    select(ChatSession).where(ChatSession.id == part.chat_id).with_for_update()
                )
            ).scalar_one_or_none()
            if chat is None:
                await session.execute(
                    delete(ActiveChatParticipant).where(
                        ActiveChatParticipant.chat_id == part.chat_id
                    )
                )
                return None

            if chat.status == "ENDED":
                await session.execute(
                    delete(ActiveChatParticipant).where(ActiveChatParticipant.chat_id == chat.id)
                )
                return None

            chat.status = "ENDED"
            chat.end_reason = clean_reason
            chat.ended_at = utc_now

            await session.execute(
                delete(ActiveChatParticipant).where(ActiveChatParticipant.chat_id == chat.id)
            )

            partner_id = (
                chat.participant_two_id
                if chat.participant_one_id == actor_user_id
                else chat.participant_one_id
            )
            users_res = await session.execute(
                select(User).where(User.id.in_([actor_user_id, partner_id]))
            )
            users_map = {u.id: u for u in users_res.scalars().all()}
            actor_user = users_map.get(actor_user_id)
            partner_user = users_map.get(partner_id)
            if actor_user is not None:
                actor_user.last_activity_at = utc_now

            if (
                chat.participant_one_sent_msg
                and chat.participant_two_sent_msg
                and not chat.is_charged
            ):
                await ChatSettlementService(
                    self._db_manager, self._settings
                ).settle_chat_in_session(session, chat, utc_now=utc_now)

            await session.flush()

            return EndChatResult(
                chat_id=chat.id,
                end_reason=clean_reason,
                actor_user_id=actor_user_id,
                actor_telegram_id=actor_user.telegram_user_id if actor_user else 0,
                partner_user_id=partner_id,
                partner_telegram_id=partner_user.telegram_user_id if partner_user else 0,
            )
