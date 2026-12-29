"""Extend durable candidate evaluations to owner-private jobs.

Revision ID: 20261228_45
Revises: 20261227_44
"""
from alembic import op
import sqlalchemy as sa


revision = "20261228_45"
down_revision = "20261227_44"
branch_labels = None
depends_on = None


def _extend(table: str, owner_unique: str, target_check: str) -> None:
    with op.batch_alter_table(table, naming_convention={
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    }) as batch:
        batch.alter_column("public_opportunity_id", existing_type=sa.Integer(), nullable=True)
        batch.add_column(sa.Column("job_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            f"fk_{table}_job_owner",
            "jobs",
            ["job_id", "owner_user_id"],
            ["id", "owner_user_id"],
            ondelete="CASCADE",
        )
        batch.create_unique_constraint(owner_unique, ["owner_user_id", "job_id"])
        batch.create_check_constraint(
            target_check,
            "(public_opportunity_id IS NOT NULL AND job_id IS NULL) OR "
            "(public_opportunity_id IS NULL AND job_id IS NOT NULL)",
        )
        if table == "public_opportunity_evaluations":
            batch.create_check_constraint(
                "ck_opportunity_evaluation_score_range", "score >= 0 AND score <= 100"
            )


def upgrade() -> None:
    # The redundant unique key permits a composite FK that proves a private
    # evaluation's owner matches the owner of its Job at the database layer.
    with op.batch_alter_table("jobs") as batch:
        batch.create_unique_constraint("uq_jobs_id_owner_user", ["id", "owner_user_id"])
    _extend(
        "public_opportunity_evaluations",
        "uq_private_evaluation_owner_job",
        "ck_opportunity_evaluation_one_target",
    )
    _extend(
        "public_opportunity_evaluation_jobs",
        "uq_private_evaluation_job_owner_job",
        "ck_opportunity_evaluation_job_one_target",
    )
    op.create_index(
        "ix_private_evaluation_owner_score",
        "public_opportunity_evaluations",
        ["owner_user_id", "job_id", "score"],
    )


def downgrade() -> None:
    # Private evaluation rows are disposable caches. JobAnalysis remains intact
    # and preserves all previously stored private score history.
    op.execute("DELETE FROM public_opportunity_evaluation_jobs WHERE job_id IS NOT NULL")
    op.execute("DELETE FROM public_opportunity_evaluations WHERE job_id IS NOT NULL")
    op.drop_index("ix_private_evaluation_owner_score", table_name="public_opportunity_evaluations")
    with op.batch_alter_table("public_opportunity_evaluation_jobs") as batch:
        batch.drop_constraint("ck_opportunity_evaluation_job_one_target", type_="check")
        batch.drop_constraint("uq_private_evaluation_job_owner_job", type_="unique")
        batch.drop_constraint("fk_public_opportunity_evaluation_jobs_job_owner", type_="foreignkey")
        batch.drop_column("job_id")
        batch.alter_column("public_opportunity_id", existing_type=sa.Integer(), nullable=False)
    with op.batch_alter_table("public_opportunity_evaluations") as batch:
        batch.drop_constraint("ck_opportunity_evaluation_score_range", type_="check")
        batch.drop_constraint("ck_opportunity_evaluation_one_target", type_="check")
        batch.drop_constraint("uq_private_evaluation_owner_job", type_="unique")
        batch.drop_constraint("fk_public_opportunity_evaluations_job_owner", type_="foreignkey")
        batch.drop_column("job_id")
        batch.alter_column("public_opportunity_id", existing_type=sa.Integer(), nullable=False)
    with op.batch_alter_table("jobs") as batch:
        batch.drop_constraint("uq_jobs_id_owner_user", type_="unique")
