"""worker claim/lease + next_attempt_at on notifications

Revision ID: 0002_worker_claim
Revises: 0001_initial
Create Date: 2026-12-10
"""

from alembic import op
import sqlalchemy as sa


revision = "0002_worker_claim"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("notifications") as batch:
        batch.add_column(
            sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch.add_column(sa.Column("claim_token", sa.String(64), nullable=True))
        batch.add_column(sa.Column("claimed_by", sa.String(128), nullable=True))
        batch.add_column(
            sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True)
        )
    # Rows queued before the worker existed are due immediately.
    op.execute(
        "UPDATE notifications SET next_attempt_at = created_at "
        "WHERE status = 'queued' AND next_attempt_at IS NULL"
    )
    op.create_index(
        "ix_notification_due", "notifications", ["status", "next_attempt_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_notification_due", table_name="notifications")
    with op.batch_alter_table("notifications") as batch:
        batch.drop_column("claim_expires_at")
        batch.drop_column("claimed_by")
        batch.drop_column("claim_token")
        batch.drop_column("next_attempt_at")
