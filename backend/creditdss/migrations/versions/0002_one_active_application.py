"""Одна незавершённая заявка клиента; историю не меняем."""

from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

WHERE = "status NOT IN ('rejected', 'issued', 'client_refused')"


def upgrade() -> None:
    # Не закрываем существующие заявки за оператора. При конфликте миграция останавливается.
    conn = op.get_bind()
    if not op.get_context().as_sql:
        duplicate_groups = conn.execute(sa.text(
            "SELECT count(*) FROM (SELECT client_id FROM applications WHERE " + WHERE +
            " GROUP BY client_id HAVING count(*) > 1) AS conflicts"
        )).scalar()
        if duplicate_groups:
            raise RuntimeError(
                f"Найдены клиенты с несколькими активными заявками ({duplicate_groups}). "
                "До миграции завершите дубликаты по кредитной политике; история сохранена.")
    op.create_index("uq_application_active_client", "applications", ["client_id"], unique=True,
                    sqlite_where=sa.text(WHERE), postgresql_where=sa.text(WHERE))


def downgrade() -> None:
    op.drop_index("uq_application_active_client", table_name="applications")
