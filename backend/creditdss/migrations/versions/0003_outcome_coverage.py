"""Явная дата наблюдения банковского исхода; без ретроспективных предположений."""
from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

WHERE = "contract_number <> ''"


def upgrade() -> None:
    if not op.get_context().as_sql:
        n = op.get_bind().execute(sa.text(
            "SELECT count(*) FROM (SELECT contract_number FROM loans WHERE " + WHERE +
            " GROUP BY contract_number HAVING count(*) > 1) AS conflicts"
        )).scalar()
        if n:
            raise RuntimeError(f"До миграции требуется сверить повторные номера договоров ({n}); история сохранена.")
    op.add_column("loans", sa.Column("outcome_observed_through", sa.Date(), nullable=True))
    op.create_index("uq_loan_contract_nonempty", "loans", ["contract_number"], unique=True,
                    sqlite_where=sa.text(WHERE), postgresql_where=sa.text(WHERE))


def downgrade() -> None:
    op.drop_index("uq_loan_contract_nonempty", table_name="loans")
    with op.batch_alter_table("loans") as table:
        table.drop_column("outcome_observed_through")
