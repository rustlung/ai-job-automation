"""Add independent manual priority overrides without rebuilding user state.

Revision ID: 20261202_0001
Revises: 20261113_0001
"""

from alembic import op
import sqlalchemy as sa

revision = "20261202_0001"
down_revision = "20261113_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "vacancy_user_states",
        sa.Column("career_priority_alt", sa.String(3), sa.CheckConstraint("career_priority_alt IS NULL OR (career_priority_alt = 'ALT' AND user_priority IS NULL)", name="ck_vacancy_user_states_career_alt"), nullable=True),
    )
    op.add_column(
        "vacancy_user_states",
        sa.Column("side_work_priority", sa.String(3), sa.CheckConstraint("side_work_priority IN ('SP1', 'SP2', 'SP3') OR side_work_priority IS NULL", name="ck_vacancy_user_states_side_work_priority"), nullable=True),
    )


def downgrade() -> None:
    connection = op.get_bind()
    count = connection.execute(sa.text("SELECT COUNT(*) FROM vacancy_user_states WHERE career_priority_alt IS NOT NULL OR side_work_priority IS NOT NULL")).scalar_one()
    if count:
        raise RuntimeError("Cannot downgrade while track-specific manual priorities exist")
    op.drop_column("vacancy_user_states", "side_work_priority")
    op.drop_column("vacancy_user_states", "career_priority_alt")
