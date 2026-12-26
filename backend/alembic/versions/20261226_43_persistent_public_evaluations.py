"""Persist owner-scoped public opportunity evaluations and durable work."""
from alembic import op
import sqlalchemy as sa


revision = "20261226_43"
down_revision = "20261223_42"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "public_opportunity_evaluations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_user_id", sa.String(160), nullable=False),
        sa.Column("public_opportunity_id", sa.Integer(), sa.ForeignKey("public_opportunities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("profile_version", sa.String(64), nullable=False),
        sa.Column("opportunity_version", sa.String(64), nullable=False),
        sa.Column("algorithm_version", sa.String(64), nullable=False),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column("eligibility_status", sa.String(40), nullable=False),
        sa.Column("recommendation", sa.String(100), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("valid_until", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("owner_user_id", "public_opportunity_id", name="uq_public_evaluation_owner_opportunity"),
    )
    op.create_index("ix_public_evaluation_owner_score", "public_opportunity_evaluations", ["owner_user_id", "score"])
    op.create_index("ix_public_evaluation_owner_eligibility", "public_opportunity_evaluations", ["owner_user_id", "eligibility_status"])

    op.create_table(
        "public_opportunity_evaluation_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_user_id", sa.String(160), nullable=False),
        sa.Column("public_opportunity_id", sa.Integer(), sa.ForeignKey("public_opportunities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("profile_version", sa.String(64), nullable=False),
        sa.Column("opportunity_version", sa.String(64), nullable=False),
        sa.Column("algorithm_version", sa.String(64), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(80), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("owner_user_id", "public_opportunity_id", name="uq_public_evaluation_job_owner_opportunity"),
        sa.CheckConstraint("status IN ('queued', 'processing', 'completed', 'failed')", name="ck_public_evaluation_job_status"),
        sa.CheckConstraint("attempts >= 0", name="ck_public_evaluation_job_attempts_nonnegative"),
    )
    op.create_index("ix_public_evaluation_job_ready", "public_opportunity_evaluation_jobs", ["status", "available_at", "lease_until"])
    op.create_index("ix_public_evaluation_job_owner", "public_opportunity_evaluation_jobs", ["owner_user_id", "status"])


def downgrade():
    op.drop_index("ix_public_evaluation_job_owner", table_name="public_opportunity_evaluation_jobs")
    op.drop_index("ix_public_evaluation_job_ready", table_name="public_opportunity_evaluation_jobs")
    op.drop_table("public_opportunity_evaluation_jobs")
    op.drop_index("ix_public_evaluation_owner_eligibility", table_name="public_opportunity_evaluations")
    op.drop_index("ix_public_evaluation_owner_score", table_name="public_opportunity_evaluations")
    op.drop_table("public_opportunity_evaluations")
