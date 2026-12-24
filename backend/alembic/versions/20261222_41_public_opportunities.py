"""Create the shared, allowlisted public opportunity catalog."""
from alembic import op
import sqlalchemy as sa

revision = "20261222_41"
down_revision = "20261112_40"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "public_opportunities",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_key", sa.String(180), nullable=False),
        sa.Column("external_key", sa.String(512), nullable=False),
        sa.Column("company", sa.String(180), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("location", sa.String(500), nullable=False, server_default=""),
        sa.Column("country", sa.String(120), nullable=False, server_default=""),
        sa.Column("category", sa.String(80), nullable=False, server_default="job"),
        sa.Column("official_url", sa.Text(), nullable=False),
        sa.Column("posted_date", sa.Date(), nullable=True),
        sa.Column("deadline", sa.Date(), nullable=True),
        sa.Column("status", sa.String(40), nullable=False, server_default="unknown"),
        sa.Column("evidence_source", sa.String(180), nullable=False, server_default=""),
        sa.Column("evidence_url", sa.Text(), nullable=False, server_default=""),
        sa.Column("evidence_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("uq_public_opportunities_identity", "public_opportunities", ["source_key", "external_key", "official_url"], unique=True)
    op.create_index("ix_public_opportunities_company", "public_opportunities", ["company"])
    op.create_index("ix_public_opportunities_country", "public_opportunities", ["country"])
    op.create_index("ix_public_opportunities_type", "public_opportunities", ["category"])


def downgrade():
    op.drop_index("ix_public_opportunities_type", table_name="public_opportunities")
    op.drop_index("ix_public_opportunities_country", table_name="public_opportunities")
    op.drop_index("ix_public_opportunities_company", table_name="public_opportunities")
    op.drop_index("uq_public_opportunities_identity", table_name="public_opportunities")
    op.drop_table("public_opportunities")
