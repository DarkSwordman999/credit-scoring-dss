"""Add optional structured events and refusal codes without rewriting history."""
import sqlalchemy as sa
from alembic import op

revision = "0007_privacy_events"
down_revision = "0006_policy_snapshot"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("decisions", sa.Column("refusal_reason_code", sa.String(32), nullable=True))
    op.add_column("integration_log", sa.Column("event_code", sa.String(50), nullable=True))
    op.add_column("integration_log", sa.Column("correlation_id", sa.String(32), nullable=True))


def downgrade():
    attrs = op.get_context().config.attributes
    if not (attrs.get("allow_disposable_privacy_events_downgrade")
            or attrs.get("allow_disposable_audit_chain_downgrade")):
        raise RuntimeError("Structured event and refusal evidence must not be discarded operationally")
    op.drop_column("integration_log", "correlation_id")
    op.drop_column("integration_log", "event_code")
    op.drop_column("decisions", "refusal_reason_code")
