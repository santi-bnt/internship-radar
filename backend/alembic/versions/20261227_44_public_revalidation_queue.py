"""Add a durable, resumable revalidation queue for the shared catalog."""
from datetime import datetime, timedelta, timezone

from alembic import op
import sqlalchemy as sa


revision = "20261227_44"
down_revision = "20261226_43"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "public_opportunity_revalidation_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("public_opportunity_id", sa.Integer(), sa.ForeignKey("public_opportunities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("opportunity_version", sa.String(64), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(80), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("public_opportunity_id", name="uq_public_revalidation_opportunity"),
        sa.CheckConstraint("status IN ('queued', 'processing', 'failed')", name="ck_public_revalidation_job_status"),
        sa.CheckConstraint("attempts >= 0", name="ck_public_revalidation_job_attempts_nonnegative"),
    )
    op.create_index(
        "ix_public_revalidation_job_ready",
        "public_opportunity_revalidation_jobs",
        ["status", "available_at", "lease_until"],
    )

    bind = op.get_bind()
    catalog = sa.table(
        "public_opportunities",
        sa.column("id", sa.Integer()),
        sa.column("payload_hash", sa.String(64)),
        sa.column("status", sa.String(40)),
        sa.column("evidence_checked_at", sa.DateTime(timezone=True)),
    )
    queue = sa.table(
        "public_opportunity_revalidation_jobs",
        sa.column("public_opportunity_id", sa.Integer()),
        sa.column("opportunity_version", sa.String(64)),
        sa.column("status", sa.String(20)),
        sa.column("attempts", sa.Integer()),
        sa.column("available_at", sa.DateTime(timezone=True)),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    now = datetime.now(timezone.utc)
    values = []
    for row in bind.execute(sa.select(
        catalog.c.id, catalog.c.payload_hash, catalog.c.status, catalog.c.evidence_checked_at,
    )).mappings():
        checked = row["evidence_checked_at"]
        if checked is not None and checked.tzinfo is None:
            checked = checked.replace(tzinfo=timezone.utc)
        cooldown = timedelta(days=30 if str(row["status"] or "").casefold() in {"closed", "expired"} else 1)
        available = checked + cooldown if checked is not None else now
        values.append({
            "public_opportunity_id": row["id"],
            "opportunity_version": row["payload_hash"],
            "status": "queued",
            "attempts": 0,
            "available_at": available,
            "created_at": now,
            "updated_at": now,
        })
    if values:
        bind.execute(sa.insert(queue), values)


def downgrade():
    op.drop_index("ix_public_revalidation_job_ready", table_name="public_opportunity_revalidation_jobs")
    op.drop_table("public_opportunity_revalidation_jobs")
