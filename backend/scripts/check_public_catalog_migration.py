"""Read-only, exact-state preflight for the reviewed public-catalog revisions."""
import argparse

from sqlalchemy import inspect, text

from app.db.session import engine

TARGET_PREDECESSORS = {
    "20261104_33": {"20261101_32"},
    "20261222_41": {"20261104_33", "20261112_40"},
    "20261223_42": {"20261222_41"},
    "20261226_43": {"20261223_42"},
    "20261227_44": {"20261226_43"},
    "20261228_45": {"20261227_44"},
}


def require_expected_revision(revisions: list[str], target: str) -> None:
    expected = TARGET_PREDECESSORS[target]
    if len(revisions) != 1 or revisions[0] not in expected:
        if revisions == ["20261101_32"] and target != "20261104_33":
            raise SystemExit(
                "Detected Neon revision 20261101_32. Revision 20261104_33 must run first; "
                "it creates and backfills discovery evidence from existing jobs."
            )
        detected = ", ".join(revisions) if revisions else "no Alembic revision"
        accepted = " or ".join(sorted(expected))
        raise SystemExit(f"Detected Neon revision {detected}; expected exactly {accepted} for target {target}. Refusing migration")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=sorted(TARGET_PREDECESSORS), default="20261222_41")
    args = parser.parse_args(argv)
    if engine.dialect.name != "postgresql":
        raise SystemExit("DATABASE_URL must target PostgreSQL/Neon; refusing a local SQLite preflight")

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "alembic_version" not in tables:
        raise SystemExit("No Alembic revision exists; refusing historical initialization")
    with engine.connect() as connection:
        revisions = connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
    require_expected_revision(revisions, args.target)
    print(f"Detected Neon revision {revisions[0]}.")
    if args.target == "20261104_33":
        print("Detected Neon revision 20261101_32. Revision 20261104_33 will backfill discovery evidence from existing jobs.")
    if args.target == "20261222_41":
        evidence_columns = {
            "opportunity_source_observations": {"id", "job_id", "owner_user_id", "observation_key", "source", "source_url", "external_id", "first_seen_at", "last_seen_at"},
            "opportunity_discovery_state": {"job_id", "owner_user_id", "availability", "closed_at", "facts", "duplicate_confidence", "duplicate_candidate_id"},
            "job_description_snapshots": {"id", "job_id", "owner_user_id", "content_hash", "description", "source_url", "recorded_at"},
        }
        for table, expected_columns in evidence_columns.items():
            if table not in tables or not expected_columns.issubset({column["name"] for column in inspector.get_columns(table)}):
                raise SystemExit(f"Revision 33 structural prerequisite is missing or incomplete: {table}")
        if "public_opportunities" in tables:
            raise SystemExit("public_opportunities already exists; inspect it instead of rerunning migration")
    elif args.target == "20261223_42" and ("public_opportunities" not in tables or "public_opportunity_tracking" in tables):
        raise SystemExit("Revision 41 catalog must exist and per-user tracking must be absent before revision 42")
    elif args.target == "20261226_43":
        required = {"public_opportunities", "public_opportunity_tracking"}
        if not required.issubset(tables):
            raise SystemExit("Revisions 41 and 42 must exist before persistent public evaluations")
        if {"public_opportunity_evaluations", "public_opportunity_evaluation_jobs"} & tables:
            raise SystemExit("Persistent evaluation tables already exist; inspect partial state instead of applying revision 43")
    elif args.target == "20261227_44":
        required = {
            "public_opportunities", "public_opportunity_tracking",
            "public_opportunity_evaluations", "public_opportunity_evaluation_jobs",
        }
        if not required.issubset(tables):
            raise SystemExit("Revisions 41, 42 and 43 must exist before public revalidation queue")
        if "public_opportunity_revalidation_jobs" in tables:
            raise SystemExit("Public revalidation queue already exists; inspect partial state instead of applying revision 44")
    elif args.target == "20261228_45":
        required = {
            "jobs", "public_opportunities", "public_opportunity_evaluations",
            "public_opportunity_evaluation_jobs", "public_opportunity_revalidation_jobs",
        }
        if not required.issubset(tables):
            raise SystemExit("Revisions 41–44 must exist before private durable opportunity scoring")
        evaluation_columns = {}
        for table in ("public_opportunity_evaluations", "public_opportunity_evaluation_jobs"):
            columns = {column["name"] for column in inspector.get_columns(table)}
            evaluation_columns[table] = columns
            if "job_id" in columns:
                raise SystemExit("Private evaluation target columns already exist; inspect partial state instead of applying revision 45")
            foreign_keys = inspector.get_foreign_keys(table)
            if any(tuple(key["constrained_columns"]) == ("job_id", "owner_user_id") for key in foreign_keys):
                raise SystemExit("Private evaluation ownership constraint already exists; inspect partial state instead of applying revision 45")
        if "job_id" not in evaluation_columns["public_opportunity_evaluations"]:
            constraints = inspector.get_check_constraints("public_opportunity_evaluations")
            if any(item["name"] == "ck_opportunity_evaluation_score_range" for item in constraints):
                raise SystemExit("Private evaluation score-range constraint already exists; inspect partial state instead of applying revision 45")
    elif args.target == "20261104_33":
        required_job_columns = {"owner_user_id", "source_name", "source_url", "external_id", "description", "first_seen_at", "last_seen_at", "last_checked_at"}
        if "jobs" not in tables or not required_job_columns.issubset({column["name"] for column in inspector.get_columns("jobs")}):
            raise SystemExit("Revision 32 jobs schema is incomplete for the reviewed discovery migration")
        if {"opportunity_source_observations", "opportunity_discovery_state", "job_description_snapshots"} & tables:
            raise SystemExit("Discovery evidence tables already exist; inspect partial state instead of applying revision 33")
        if {"public_opportunities", "public_opportunity_tracking"} & tables:
            raise SystemExit("A later public catalog table already exists; inspect partial state instead of applying revision 33")
    if args.target == "20261223_42":
        from app.services.public_opportunity_catalog import validate_public_catalog_schema

        validate_public_catalog_schema(engine)
    elif args.target == "20261226_43":
        from app.services.shared_opportunities import validate_tracking_schema

        validate_tracking_schema(engine)
    elif args.target == "20261227_44":
        from app.services.shared_opportunities import validate_tracking_schema, validate_evaluation_schema

        validate_tracking_schema(engine)
        validate_evaluation_schema(engine)
    with engine.connect() as connection:
        can_create = connection.execute(text("SELECT has_schema_privilege(current_user, 'public', 'CREATE')")).scalar_one()
    if not can_create:
        raise SystemExit("Neon role lacks CREATE on public schema")
    print(f"Preconditions pass: compatible predecessor for {args.target}, target-specific schema state, required DDL permission present.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
