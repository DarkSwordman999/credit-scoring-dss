"""Append-only underwriting revisions and issuance intent; preserve all old rows."""
import sqlalchemy as sa
from alembic import op

revision = "0008_application_history"
down_revision = "0007_privacy_events"
branch_labels = None
depends_on = None


def _link(table, name, target):
    if op.get_bind().dialect.name == "sqlite":
        # SQLite supports adding a nullable inline FK without recreating a table;
        # do not drop pre-existing indexes, constraints or historical rows.
        op.execute(f"ALTER TABLE {table} ADD COLUMN {name} INTEGER REFERENCES {target}(id)")
    else:
        op.add_column(table, sa.Column(name, sa.Integer(), sa.ForeignKey(f"{target}.id"), nullable=True))


def _guard(table):
    if op.get_bind().dialect.name == "postgresql":
        op.execute(f"CREATE TRIGGER {table}_readonly BEFORE UPDATE OR DELETE ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION audit_log_readonly()")
    else:
        for verb in ("UPDATE", "DELETE"):
            op.execute(f"CREATE TRIGGER {table}_no_{verb.lower()} BEFORE {verb} ON {table} "
                       "BEGIN SELECT RAISE(ABORT, 'historical record is immutable'); END")


def upgrade():
    op.create_table(
        "application_revisions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("application_id", sa.Integer(), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(20), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("captured_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("captured_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("application_id", "revision_no", name="uq_application_revision_no"),
        sa.CheckConstraint("stage IN ('draft', 'registered', 'review_refresh')", name="ck_application_revision_stage"),
    )
    _guard("application_revisions")
    _link("scoring_results", "application_revision_id", "application_revisions")
    op.add_column("scoring_results", sa.Column("evaluation_snapshot", sa.JSON(none_as_null=True), nullable=True))
    _link("decisions", "scoring_result_id", "scoring_results")
    _link("decisions", "application_revision_id", "application_revisions")
    op.create_table(
        "issuance_intents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("application_id", sa.Integer(), sa.ForeignKey("applications.id"), nullable=False, unique=True),
        sa.Column("decision_id", sa.Integer(), sa.ForeignKey("decisions.id"), nullable=False, unique=True),
        sa.Column("operation_id", sa.String(64), nullable=False, unique=True),
        sa.Column("payload_mac", sa.String(64), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    _guard("issuance_intents")
    _link("loans", "issuance_intent_id", "issuance_intents")
    op.create_index("uq_loans_issuance_intent_id", "loans", ["issuance_intent_id"], unique=True)


def downgrade():
    # Only migration tests explicitly marked disposable may remove evidence.
    if not op.get_context().config.attributes.get("allow_disposable_audit_chain_downgrade"):
        raise RuntimeError("Historical evidence cannot be removed by downgrade")
    op.drop_index("uq_loans_issuance_intent_id", table_name="loans")
    op.drop_column("loans", "issuance_intent_id")
    op.drop_table("issuance_intents")
    op.drop_column("decisions", "scoring_result_id")
    op.drop_column("decisions", "application_revision_id")
    op.drop_column("scoring_results", "evaluation_snapshot")
    op.drop_column("scoring_results", "application_revision_id")
    op.drop_table("application_revisions")
