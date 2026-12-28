"""Upgrade a schema-only Neon clone and prove existing structure is unchanged."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from app.db.session import engine
from app.services.public_opportunity_catalog import validate_public_catalog_schema
from app.services.shared_opportunities import validate_evaluation_schema, validate_tracking_schema
from scripts.audit_public_catalog_migration import (
    PUBLIC_CATALOG_TABLES,
    audit_revision_40_schema,
    schema_fingerprint,
)


ROOT = Path(__file__).parents[1]


def main() -> int:
    if engine.dialect.name != "postgresql":
        raise SystemExit("TEST_DATABASE_URL must point to the isolated PostgreSQL clone.")

    before = audit_revision_40_schema(engine, expected_schema="public")["schema_fingerprint"]
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "20261227_44")

    after = schema_fingerprint(engine, excluded_tables=PUBLIC_CATALOG_TABLES)
    if before["digest"] != after["digest"]:
        raise SystemExit(
            "Upgrade changed an existing table, column, default, index, constraint, or trigger in the schema-only clone."
        )

    with engine.connect() as connection:
        version = connection.execute(
            text("SELECT version_num FROM public.alembic_version ORDER BY version_num")
        ).scalars().all()
        if version != ["20261227_44"]:
            raise SystemExit(f"Schema-only clone ended at {version!r}; expected revision 20261227_44.")
        inspector = inspect(connection)
        if not PUBLIC_CATALOG_TABLES.issubset(set(inspector.get_table_names(schema="public"))):
            raise SystemExit("The expected public catalog tables were not created in the clone.")

    validate_public_catalog_schema(engine)
    validate_tracking_schema(engine)
    validate_evaluation_schema(engine)
    print(
        "Schema-only Neon clone passed: 20261112_40 -> 20261227_44; "
        "all pre-existing structural fingerprints, including server defaults, are identical."
    )
    print("Only four shared-catalog and owner-scoped evaluation tables were added; no user rows were cloned.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
