"""Идемпотентность создания: таблица добавляется без изменения существующих заявок."""
import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "application_requests",
        sa.Column("officer_id", sa.Integer(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("key_hash", sa.String(64), primary_key=True),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("application_id", sa.Integer(), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_application_requests_application_id", "application_requests", ["application_id"])


def downgrade():
    op.drop_table("application_requests")
