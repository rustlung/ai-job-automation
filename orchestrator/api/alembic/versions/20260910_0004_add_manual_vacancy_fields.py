"""add manual vacancy fields

Revision ID: 20260910_0004
Revises: 20260910_0003
"""
from alembic import op
import sqlalchemy as sa
from contextlib import contextmanager

revision = "20260910_0004"
down_revision = "20260910_0003"
branch_labels = None
depends_on = None

@contextmanager
def _preserve_sqlite_references():
    connection = op.get_bind()
    sqlite = connection.dialect.name == "sqlite"
    enabled = bool(connection.exec_driver_sql("PRAGMA foreign_keys").scalar()) if sqlite else False
    if enabled:
        with op.get_context().autocommit_block():
            op.execute("PRAGMA foreign_keys=OFF")
        if connection.exec_driver_sql("PRAGMA foreign_keys").scalar() != 0:
            raise RuntimeError("Cannot rebuild vacancies while SQLite foreign keys are enabled")
    try:
        yield
    finally:
        if enabled:
            with op.get_context().autocommit_block():
                op.execute("PRAGMA foreign_keys=ON")
            if connection.exec_driver_sql("PRAGMA foreign_keys").scalar() != 1:
                raise RuntimeError("Cannot restore SQLite foreign key enforcement")


def upgrade() -> None:
    with _preserve_sqlite_references():
        with op.batch_alter_table("vacancies") as batch:
            batch.alter_column("url", existing_type=sa.String(length=2048), nullable=True)
            batch.add_column(sa.Column("origin", sa.String(length=32), nullable=True))

def downgrade() -> None:
    with _preserve_sqlite_references():
        with op.batch_alter_table("vacancies") as batch:
            batch.drop_column("origin")
            batch.alter_column("url", existing_type=sa.String(length=2048), nullable=False)
