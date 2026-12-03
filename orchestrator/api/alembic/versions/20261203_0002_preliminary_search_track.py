"""Persist preliminary outcome ownership without rewriting historical rows."""
from alembic import op
import sqlalchemy as sa

revision = "20261203_0002"
down_revision = "20261203_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("vacancy_preliminary_outcomes", sa.Column("search_track", sa.String(16), sa.CheckConstraint("search_track IS NULL OR search_track IN ('career', 'side_work')", name="ck_preliminary_outcome_search_track"), nullable=True))


def downgrade() -> None:
    count = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM vacancy_preliminary_outcomes WHERE search_track = 'side_work'")).scalar_one()
    if count:
        raise RuntimeError("Cannot downgrade while Side Work preliminary outcomes exist")
    op.drop_column("vacancy_preliminary_outcomes", "search_track")
