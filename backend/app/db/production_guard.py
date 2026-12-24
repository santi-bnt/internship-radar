"""Fail closed when an automation CLI is pointed at local SQLite or an old schema."""
from sqlalchemy import inspect, text


def require_production_catalog_database(engine) -> None:
    if engine.dialect.name != "postgresql":
        raise RuntimeError("Production opportunity automation requires Neon/PostgreSQL; local SQLite is disabled")
    tables = set(inspect(engine).get_table_names())
    if not {"alembic_version", "public_opportunities", "public_opportunity_tracking"}.issubset(tables):
        raise RuntimeError("Production catalog schema is incomplete; apply reviewed migrations first")
    with engine.connect() as connection:
        revisions = connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
    if revisions != ["20261223_42"]:
        raise RuntimeError("Production catalog automation requires Alembic revision 20261223_42")
    from app.services.public_opportunity_catalog import validate_public_catalog_schema
    from app.services.shared_opportunities import validate_tracking_schema

    validate_public_catalog_schema(engine)
    validate_tracking_schema(engine)
