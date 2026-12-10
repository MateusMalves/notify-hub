"""monotonic claim_generation fencing token on notifications

Revision ID: 0003_claim_generation
Revises: 0002_worker_claim
Create Date: 2026-12-10
"""

from alembic import op
import sqlalchemy as sa


revision = "0003_claim_generation"
down_revision = "0002_worker_claim"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("notifications") as batch:
        batch.add_column(
            sa.Column(
                "claim_generation",
                sa.Integer(),
                nullable=False,
                server_default="0",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("notifications") as batch:
        batch.drop_column("claim_generation")
