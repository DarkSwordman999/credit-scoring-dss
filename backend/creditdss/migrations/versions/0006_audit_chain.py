"""Add transactional chain metadata without rewriting existing audit events."""
import hashlib

import sqlalchemy as sa
from alembic import op

revision = "0006_audit_chain"
down_revision = "0005"
branch_labels = None
depends_on = None

GENESIS = hashlib.sha256(b"creditdss-audit-chain-v1").hexdigest()


def upgrade():
    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        # Block concurrent INSERT only during boundary capture. Do not edit rows.
        op.execute("LOCK TABLE audit_log IN SHARE MODE")
    state = op.create_table(
        "audit_chain_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("legacy_max_id", sa.Integer(), nullable=False),
        sa.Column("legacy_count", sa.Integer(), nullable=False),
        sa.Column("last_audit_id", sa.Integer(), nullable=False),
        sa.Column("last_hash", sa.String(64), nullable=False),
        sa.Column("entry_count", sa.Integer(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_audit_chain_singleton"),
    )
    op.create_table(
        "audit_chain_entries",
        sa.Column("audit_id", sa.Integer(), sa.ForeignKey("audit_log.id"), primary_key=True),
        sa.Column("prev_hash", sa.String(64), nullable=False),
        sa.Column("record_hash", sa.String(64), nullable=False),
    )
    op.create_table(
        "privacy_withdrawal_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("application_id", sa.Integer(), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column("recorded_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("recorded_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("application_id", "kind", name="uq_privacy_withdrawal_application_kind"),
        sa.CheckConstraint("kind IN ('pd', 'bki')", name="ck_privacy_withdrawal_kind"),
        sa.CheckConstraint("status = 'pending_review'", name="ck_privacy_withdrawal_pending"),
    )
    boundary, count = conn.execute(sa.text("SELECT COALESCE(MAX(id), 0), COUNT(*) FROM audit_log")).one()
    conn.execute(state.insert().values(id=1, legacy_max_id=boundary, legacy_count=count,
                                      last_audit_id=boundary, last_hash=GENESIS, entry_count=0))
    if conn.dialect.name == "postgresql":
        op.execute("CREATE TRIGGER audit_chain_entries_no_update BEFORE UPDATE OR DELETE ON audit_chain_entries "
                   "FOR EACH ROW EXECUTE FUNCTION audit_log_readonly()")
    else:
        for verb in ("UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER audit_chain_entries_no_{verb.lower()} BEFORE {verb} ON audit_chain_entries "
                       "BEGIN SELECT RAISE(ABORT, 'audit_chain_entries is append-only'); END")


def downgrade():
    # Restrict evidence destruction to explicitly disposable migration-test DBs.
    if not op.get_context().config.attributes.get("allow_disposable_audit_chain_downgrade"):
        raise RuntimeError("Audit chain metadata must not be discarded during an operational downgrade")
    op.drop_table("privacy_withdrawal_requests")
    op.drop_table("audit_chain_entries")
    op.drop_table("audit_chain_state")
