"""Opt-in durable snapshot scoring jobs; no updates to previous records."""
import sqlalchemy as sa
from alembic import op

revision = "0009_scoring_jobs"
down_revision = "0008_application_history"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "scoring_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("application_id", sa.Integer(), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column("application_revision_id", sa.Integer(), sa.ForeignKey("application_revisions.id"), nullable=False),
        sa.Column("prior_result_id", sa.Integer(), sa.ForeignKey("scoring_results.id"), nullable=True),
        sa.Column("result_id", sa.Integer(), sa.ForeignKey("scoring_results.id"), nullable=True, unique=True),
        sa.Column("requested_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("operation_id", sa.String(64), nullable=False, unique=True),
        sa.Column("snapshot_json", sa.Text(), nullable=False),
        sa.Column("snapshot_sha256", sa.String(64), nullable=False),
        sa.Column("route_mac", sa.String(64), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("attempt_limit", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(), nullable=False),
        sa.Column("lease_token", sa.String(32), nullable=True),
        sa.Column("lease_until", sa.DateTime(), nullable=True),
        sa.Column("failure_code", sa.String(32), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("state IN ('queued','running','done','failed','cancelled')", name="ck_scoring_job_state"),
        sa.CheckConstraint("attempts >= 0 AND attempt_limit >= 1", name="ck_scoring_job_attempts"),
        sa.CheckConstraint("(state = 'done' AND result_id IS NOT NULL) OR (state <> 'done' AND result_id IS NULL)", name="ck_scoring_job_result"),
        sa.CheckConstraint("(state = 'running' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) OR (state <> 'running' AND lease_token IS NULL AND lease_until IS NULL)", name="ck_scoring_job_lease"),
    )
    op.create_index("ix_scoring_jobs_application_id", "scoring_jobs", ["application_id"])
    op.create_index("ix_scoring_job_due", "scoring_jobs", ["state", "available_at", "lease_until"])
    op.create_index("uq_scoring_job_active_app", "scoring_jobs", ["application_id"], unique=True,
                    postgresql_where=sa.text("state IN ('queued','running')"),
                    sqlite_where=sa.text("state IN ('queued','running')"))
    # Protect immutable input/identity. A job may update only its execution state.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""CREATE FUNCTION scoring_job_immutable() RETURNS trigger AS $$ BEGIN
          IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Scoring jobs must be retained'; END IF;
          IF ROW(OLD.id, OLD.application_id, OLD.application_revision_id, OLD.prior_result_id, OLD.requested_by,
                 OLD.operation_id, OLD.snapshot_json, OLD.snapshot_sha256, OLD.created_at)
          IS DISTINCT FROM ROW(NEW.id, NEW.application_id, NEW.application_revision_id, NEW.prior_result_id, NEW.requested_by,
                 NEW.operation_id, NEW.snapshot_json, NEW.snapshot_sha256, NEW.created_at)
          OR OLD.state IN ('done','cancelled') THEN
            RAISE EXCEPTION 'Scoring job evidence is immutable';
          END IF; RETURN NEW;
        END; $$ LANGUAGE plpgsql""")
        op.execute("CREATE TRIGGER scoring_job_immutable BEFORE UPDATE OR DELETE ON scoring_jobs "
                   "FOR EACH ROW EXECUTE FUNCTION scoring_job_immutable()")
    else:
        op.execute("""CREATE TRIGGER scoring_job_input_immutable BEFORE UPDATE ON scoring_jobs
          WHEN OLD.id IS NOT NEW.id OR OLD.application_id IS NOT NEW.application_id
            OR OLD.application_revision_id IS NOT NEW.application_revision_id
            OR OLD.prior_result_id IS NOT NEW.prior_result_id
            OR OLD.requested_by IS NOT NEW.requested_by
            OR OLD.operation_id IS NOT NEW.operation_id
            OR OLD.snapshot_json IS NOT NEW.snapshot_json
            OR OLD.snapshot_sha256 IS NOT NEW.snapshot_sha256
            OR OLD.created_at IS NOT NEW.created_at
            OR OLD.state IN ('done','cancelled')
          BEGIN SELECT RAISE(ABORT, 'Scoring job evidence is immutable'); END""")
        op.execute("CREATE TRIGGER scoring_job_no_delete BEFORE DELETE ON scoring_jobs "
                   "BEGIN SELECT RAISE(ABORT, 'Scoring jobs must be retained'); END")


def downgrade():
    attrs = op.get_context().config.attributes
    if not attrs.get("allow_disposable_audit_chain_downgrade"):
        raise RuntimeError("Scoring job evidence cannot be removed by operational downgrade")
    op.drop_table("scoring_jobs")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION IF EXISTS scoring_job_immutable()")
