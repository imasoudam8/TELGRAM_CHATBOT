"""add_report_uniqueness_and_moderation_escalations

Revision ID: 8f3c2d9a4e11
Revises: 1bd79760419b
Create Date: 2026-11-27 08:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "8f3c2d9a4e11"
down_revision: str | None = "1bd79760419b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Harden reports duplicate protection & 30-day window query performance
    op.create_index(
        "uq_reports_active_pending_pair",
        "reports",
        ["reporter_id", "reported_user_id"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING'"),
    )
    op.create_index(
        "uq_reports_reporter_target_chat",
        "reports",
        ["reporter_id", "reported_user_id", "chat_session_id"],
        unique=True,
        postgresql_where=sa.text("chat_session_id IS NOT NULL"),
    )
    op.create_index(
        "idx_reports_reported_window",
        "reports",
        ["reported_user_id", "created_at"],
        unique=False,
    )

    # 2. Create moderation_escalations table for >=5 distinct-reporter 30d review workflow
    op.create_table(
        "moderation_escalations",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("reported_user_id", sa.BigInteger(), nullable=False),
        sa.Column("trigger_report_id", sa.BigInteger(), nullable=True),
        sa.Column("distinct_reporter_count", sa.Integer(), nullable=False),
        sa.Column("window_days", sa.Integer(), server_default=sa.text("30"), nullable=False),
        sa.Column("window_start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=20), server_default=sa.text("'OPEN'"), nullable=False),
        sa.Column("alert_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "alert_recipient_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("reviewed_by_admin_id", sa.BigInteger(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution_notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_moderation_escalations"),
        sa.ForeignKeyConstraint(
            ["reported_user_id"],
            ["users.id"],
            name="fk_moderation_escalations_reported_user_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["trigger_report_id"],
            ["reports.id"],
            name="fk_moderation_escalations_trigger_report_id",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["reviewed_by_admin_id"],
            ["users.id"],
            name="fk_moderation_escalations_reviewed_by_admin_id",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "distinct_reporter_count >= 5",
            name="chk_moderation_escalations_threshold_min",
        ),
        sa.CheckConstraint(
            "window_days >= 1",
            name="chk_moderation_escalations_window_days",
        ),
        sa.CheckConstraint(
            "alert_recipient_count >= 0",
            name="chk_moderation_escalations_alert_count",
        ),
        sa.CheckConstraint(
            "status IN ('OPEN', 'UNDER_REVIEW', 'RESOLVED')",
            name="chk_moderation_escalations_status_valid",
        ),
    )
    op.create_index(
        "uq_moderation_escalations_active_target",
        "moderation_escalations",
        ["reported_user_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('OPEN', 'UNDER_REVIEW')"),
    )
    op.create_index(
        "idx_moderation_escalations_status_created",
        "moderation_escalations",
        ["status", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "idx_moderation_escalations_status_created",
        table_name="moderation_escalations",
    )
    op.drop_index(
        "uq_moderation_escalations_active_target",
        table_name="moderation_escalations",
    )
    op.drop_table("moderation_escalations")
    op.drop_index("idx_reports_reported_window", table_name="reports")
    op.drop_index("uq_reports_reporter_target_chat", table_name="reports")
    op.drop_index("uq_reports_active_pending_pair", table_name="reports")
