"""initial schema: templates, preferences, notifications, attempts

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-10
"""

from alembic import op
import sqlalchemy as sa


revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "notification_templates",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column(
            "channel",
            sa.Enum("email", "sms", "push", name="channel"),
            nullable=False,
        ),
        sa.Column(
            "category",
            sa.Enum("transactional", "marketing", name="category"),
            nullable=False,
        ),
        sa.Column("subject", sa.String(length=300), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("key", name="uq_template_key"),
    )
    op.create_index(
        "ix_template_channel_category",
        "notification_templates",
        ["channel", "category"],
    )
    op.create_table(
        "user_preferences",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=128), nullable=False),
        sa.Column(
            "channel",
            sa.Enum("email", "sms", "push", name="channel"),
            nullable=False,
        ),
        sa.Column(
            "category",
            sa.Enum("transactional", "marketing", name="category"),
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "user_id", "channel", "category", name="uq_preference_user_chan_cat"
        ),
    )
    op.create_index(
        "ix_user_preferences_user_id", "user_preferences", ["user_id"]
    )
    op.create_table(
        "notifications",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("fingerprint", sa.String(length=64), nullable=True),
        sa.Column("user_id", sa.String(length=128), nullable=False),
        sa.Column("template_key", sa.String(length=64), nullable=False),
        sa.Column(
            "channel",
            sa.Enum("email", "sms", "push", name="channel"),
            nullable=False,
        ),
        sa.Column(
            "category",
            sa.Enum("transactional", "marketing", name="category"),
            nullable=False,
        ),
        sa.Column("variables", sa.JSON(), nullable=False),
        sa.Column("rendered_subject", sa.String(length=300), nullable=True),
        sa.Column("rendered_body", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "queued", "sent", "failed", "suppressed",
                name="notificationstatus",
            ),
            nullable=False,
        ),
        sa.Column("suppress_reason", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "idempotency_key", name="uq_notification_idempotency"
        ),
    )
    op.create_index(
        "ix_notification_user_status", "notifications", ["user_id", "status"]
    )
    op.create_table(
        "delivery_attempts",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("notification_id", sa.String(length=36), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column(
            "outcome",
            sa.Enum("success", "failure", name="attemptoutcome"),
            nullable=False,
        ),
        sa.Column("error", sa.String(length=300), nullable=True),
        sa.Column("backoff_seconds", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["notification_id"], ["notifications.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "notification_id", "attempt_no", name="uq_attempt_notification_no"
        ),
    )
    op.create_index(
        "ix_delivery_attempts_notification_id",
        "delivery_attempts",
        ["notification_id"],
    )


def downgrade() -> None:
    op.drop_table("delivery_attempts")
    op.drop_table("notifications")
    op.drop_table("user_preferences")
    op.drop_table("notification_templates")
