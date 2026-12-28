"""Новые дубли запрещены; исторические заявки и статусы сохраняются."""
from alembic import op
import sqlalchemy as sa

from creditdss.migrations.active_application_guard import TABLE, install, uninstall

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    install()


def downgrade() -> None:
    if op.get_context().as_sql or sa.inspect(op.get_bind()).has_table(TABLE):
        uninstall()
    else:
        # Совместимость с экземплярами, где установлена исходная редакция 0002.
        op.drop_index("uq_application_active_client", table_name="applications")
