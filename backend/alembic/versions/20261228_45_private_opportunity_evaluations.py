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


_JOBS_OWNER_UNIQUE = "uq_jobs_id_owner_user"
_JOBS_OWNER_UNIQUE_MARKER = "managed-by:20261228_45_private_opportunity_evaluations"


def _ensure_jobs_owner_unique() -> None:
    """Create the composite key only when absent, and record migration ownership.

    Compatibility fixtures built from current ORM metadata already contain this
    constraint. Validate the shape before accepting it so a name collision never
    hides a broken schema.
    """
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = next(
        (item for item in inspector.get_unique_constraints("jobs") if item.get("name") == _JOBS_OWNER_UNIQUE),
        None,
    )
    if existing is not None:
        if tuple(existing.get("column_names") or ()) != ("id", "owner_user_id"):
            raise RuntimeError(
                f"Existing {_JOBS_OWNER_UNIQUE} does not uniquely cover (id, owner_user_id)."
            )
        return

    op.create_unique_constraint(_JOBS_OWNER_UNIQUE, "jobs", ["id", "owner_user_id"])
    op.execute(sa.text(
        "COMMENT ON CONSTRAINT uq_jobs_id_owner_user ON jobs "
        "IS 'managed-by:20261228_45_private_opportunity_evaluations'"
    ))


def _drop_jobs_owner_unique_if_owned() -> None:
    """Drop only the exact unique constraint introduced by this migration."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = next(
        (item for item in inspector.get_unique_constraints("jobs") if item.get("name") == _JOBS_OWNER_UNIQUE),
        None,
    )
    if existing is None:
        return
    if tuple(existing.get("column_names") or ()) != ("id", "owner_user_id"):
        raise RuntimeError(
            f"Existing {_JOBS_OWNER_UNIQUE} changed shape; refusing destructive downgrade."
        )
    if bind.dialect.name != "postgresql":
        # SQLite compatibility fixtures can verify preservation of a preexisting
        # key, but cannot carry PostgreSQL's migration ownership comment.
        return
    marker = bind.execute(sa.text(
        "SELECT obj_description(c.oid, 'pg_constraint') "
        "FROM pg_constraint AS c "
        "WHERE c.conname = :constraint_name AND c.conrelid = to_regclass('jobs')"
    ), {"constraint_name": _JOBS_OWNER_UNIQUE}).scalar_one_or_none()
    if marker == _JOBS_OWNER_UNIQUE_MARKER:
        op.drop_constraint(_JOBS_OWNER_UNIQUE, "jobs", type_="unique")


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
    _ensure_jobs_owner_unique()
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
    _drop_jobs_owner_unique_if_owned()
