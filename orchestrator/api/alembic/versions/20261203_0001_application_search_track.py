"""Preserve the search family selected when an application is created.

Revision ID: 20261203_0001
Revises: 20261202_0003
"""
from alembic import op
import sqlalchemy as sa

revision = "20261203_0001"
down_revision = "20261202_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("applications", sa.Column("search_track", sa.String(16), sa.CheckConstraint("search_track IN ('career', 'side_work')", name="ck_applications_search_track"), nullable=False, server_default="career"))


def downgrade() -> None:
    count = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM applications WHERE search_track != 'career'")).scalar_one()
    if count:
        raise RuntimeError("Cannot downgrade while Side Work applications exist")
    op.drop_column("applications", "search_track")
