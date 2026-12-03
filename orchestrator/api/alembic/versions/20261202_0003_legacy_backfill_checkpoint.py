"""Track completion of the one-time legacy Career backfill.

Revision ID: 20261202_0003
Revises: 20261202_0002
"""

from alembic import op
import sqlalchemy as sa

revision = "20261202_0003"
down_revision = "20261202_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "legacy_analysis_backfill_checkpoints",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("classified_count", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    count = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM legacy_analysis_backfill_checkpoints")).scalar_one()
    if count:
        raise RuntimeError("Cannot downgrade while legacy backfill checkpoint exists")
    op.drop_table("legacy_analysis_backfill_checkpoints")
