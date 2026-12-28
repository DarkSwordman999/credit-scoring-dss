"""Единая защита также для БД с ранее применённой строгой миграцией 0002."""
from alembic import op
import sqlalchemy as sa
from creditdss.migrations.active_application_guard import TABLE, install

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("Apply 0004 online: the previous migration version must be inspected")
    conn = op.get_bind()
    if not sa.inspect(conn).has_table(TABLE):
        install()
        op.drop_index("uq_application_active_client", table_name="applications")


def downgrade() -> None:
    # Исправленная 0002 уже использует этот механизм; откат 0004 не ослабляет
    # защиту и не пытается создать UNIQUE поверх исторических конфликтов.
    pass
