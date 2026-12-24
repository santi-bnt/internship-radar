"""Add private per-user tracking for shared public opportunities."""
from alembic import op
import sqlalchemy as sa

revision = "20261223_42"
down_revision = "20261222_41"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "public_opportunity_tracking",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner_user_id", sa.String(160), nullable=False),
        sa.Column(
            "public_opportunity_id",
            sa.Integer(),
            sa.ForeignKey("public_opportunities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "materialized_job_id",
            sa.Integer(),
            sa.ForeignKey("jobs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("details", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("owner_user_id", "public_opportunity_id", name="uq_public_tracking_owner_opportunity"),
        sa.UniqueConstraint("materialized_job_id", name="uq_public_tracking_materialized_job"),
    )
    op.create_index("ix_public_opportunity_tracking_owner_user_id", "public_opportunity_tracking", ["owner_user_id"])


def downgrade():
    op.drop_index("ix_public_opportunity_tracking_owner_user_id", table_name="public_opportunity_tracking")
    op.drop_table("public_opportunity_tracking")
