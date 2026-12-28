"""Fail closed when an automation CLI is pointed at local SQLite or an old schema."""
from sqlalchemy import inspect, text


def require_production_catalog_database(engine) -> None:
    if engine.dialect.name != "postgresql":
        raise RuntimeError("Production opportunity automation requires Neon/PostgreSQL; local SQLite is disabled")
    tables = set(inspect(engine).get_table_names())
    required = {
        "alembic_version",
        "public_opportunities",
        "public_opportunity_tracking",
        "public_opportunity_evaluations",
        "public_opportunity_evaluation_jobs",
        "public_opportunity_revalidation_jobs",
    }
    if not required.issubset(tables):
        raise RuntimeError("Production catalog and persistent evaluation schema are incomplete; apply reviewed migrations first")
    with engine.connect() as connection:
        revisions = connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
    if revisions != ["20261227_44"]:
        raise RuntimeError("Production catalog automation requires Alembic revision 20261227_44")
    from app.services.public_opportunity_catalog import validate_public_catalog_schema
    from app.services.shared_opportunities import validate_tracking_schema
    from app.services.shared_opportunities import validate_evaluation_schema

    validate_public_catalog_schema(engine)
    validate_tracking_schema(engine)
    validate_evaluation_schema(engine)
    from app.services.public_opportunity_revalidation import revalidation_schema_problems

    problems = revalidation_schema_problems(engine)
    if problems:
        raise RuntimeError("Public revalidation schema is incomplete: " + "; ".join(problems))
