"""Снимок применённой кредитной политики; существующие записи не пересчитываются."""
import sqlalchemy as sa
from alembic import op

revision = "0006_policy_snapshot"
down_revision = "0006_audit_chain"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("scoring_results", sa.Column("policy_snapshot", sa.JSON(none_as_null=True), nullable=True))


def downgrade():
    op.drop_column("scoring_results", "policy_snapshot")
