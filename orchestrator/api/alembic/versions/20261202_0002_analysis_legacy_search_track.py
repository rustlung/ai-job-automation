"""Add explicit classification for verified historical analyses.

Revision ID: 20261202_0002
Revises: 20261202_0001
"""

from alembic import op
import sqlalchemy as sa

revision = "20261202_0002"
down_revision = "20261202_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("vacancy_analyses", sa.Column(
        "legacy_search_track", sa.String(16),
        sa.CheckConstraint("legacy_search_track IS NULL OR legacy_search_track IN ('career', 'side_work')", name="ck_analysis_legacy_search_track"),
        nullable=True,
    ))


def downgrade() -> None:
    count = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM vacancy_analyses WHERE legacy_search_track IS NOT NULL")).scalar_one()
    if count:
        raise RuntimeError("Cannot downgrade while legacy analysis classifications exist")
    op.drop_column("vacancy_analyses", "legacy_search_track")
