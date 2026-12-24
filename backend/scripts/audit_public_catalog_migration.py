"""Read-only structural audit for Neon currently at migration revision 40."""

from __future__ import annotations

import re

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import CheckConstraint, MetaData, inspect, text
from sqlalchemy.engine import Engine, make_url

from app import models  # noqa: F401 - register all mapped tables
from app.core.config import settings
from app.db.session import Base, engine


LEGACY_REVISION = "20261112_40"
PUBLIC_CATALOG_TABLES = {"public_opportunities", "public_opportunity_tracking"}


def expected_revision_40_metadata() -> MetaData:
    """Return current modeled schema excluding tables added by revisions 41 and 42."""
    expected = MetaData()
    for table in Base.metadata.sorted_tables:
        if table.name not in PUBLIC_CATALOG_TABLES:
            table.to_metadata(expected)
    return expected


def _diff_label(diff: tuple) -> str:
    kind = str(diff[0])
    target = diff[1] if len(diff) > 1 else None
    if isinstance(target, tuple):
        names = [str(value) for value in target if isinstance(value, str)]
        label = ".".join(names[-2:])
    else:
        table = getattr(target, "table", None)
        table_name = getattr(table, "name", None)
        name = getattr(target, "name", None)
        label = ".".join(str(value) for value in (table_name, name) if value)
    return f"{kind}:{label or 'schema object'}"


def audit_revision_40_schema(
    bind: Engine, *, expected_schema: str | None = None
) -> dict[str, object]:
    """Compare revision 40's live PostgreSQL structure to modeled revision-40 structure.

    The transaction is made read-only before the first catalog query. This function
    reads the Alembic version and PostgreSQL metadata only; it never reads user rows.
    """
    if bind.dialect.name != "postgresql":
        raise SystemExit("The revision 40 audit requires PostgreSQL/Neon; refusing SQLite.")

    with bind.connect() as connection:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        inspector = inspect(connection)
        schema_name = connection.execute(text("SELECT current_schema()")).scalar_one()
        if expected_schema is not None and schema_name != expected_schema:
            raise SystemExit(
                f"Expected PostgreSQL schema {expected_schema}; current schema is {schema_name}."
            )
        tables = set(inspector.get_table_names(schema=schema_name))
        if "alembic_version" not in tables:
            raise SystemExit("No current-schema alembic_version table exists; refusing reconciliation.")
        revisions = connection.execute(
            text("SELECT version_num FROM alembic_version ORDER BY version_num")
        ).scalars().all()
        if revisions != [LEGACY_REVISION]:
            raise SystemExit(
                "Expected exactly Alembic revision 20261112_40; found "
                f"{', '.join(revisions) if revisions else 'no revision'}. Refusing reconciliation."
            )

        present_catalog_tables = PUBLIC_CATALOG_TABLES & tables
        if present_catalog_tables:
            names = ", ".join(sorted(present_catalog_tables))
            raise SystemExit(
                f"Revision 40 unexpectedly has later catalog table(s): {names}; inspect manually."
            )

        expected_metadata = expected_revision_40_metadata()
        context = MigrationContext.configure(
            connection,
            opts={"compare_type": True, "compare_server_default": True},
        )
        differences = compare_metadata(context, expected_metadata)
        check_differences = []
        for table in expected_metadata.tables.values():
            expected_checks = {
                _normalize_check(str(constraint.sqltext))
                for constraint in table.constraints
                if isinstance(constraint, CheckConstraint)
            }
            actual_checks = {
                _normalize_check(str(constraint.get("sqltext", "")))
                for constraint in inspector.get_check_constraints(
                    table.name, schema=schema_name
                )
            }
            if expected_checks != actual_checks:
                check_differences.append(f"check-constraints:{table.name}")
        triggers = connection.execute(
            text(
                "SELECT trg.tgname "
                "FROM pg_trigger AS trg "
                "JOIN pg_class AS relation ON relation.oid = trg.tgrelid "
                "JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace "
                "WHERE namespace.nspname = :schema AND NOT trg.tgisinternal "
                "ORDER BY trg.tgname"
            ),
            {"schema": schema_name},
        ).scalars().all()

    labels = [_diff_label(diff) for diff in differences]
    if labels or check_differences or triggers:
        details = "; ".join(
            labels
            + check_differences
            + [f"unexpected-trigger:{name}" for name in triggers]
        )
        raise SystemExit(
            "Revision 40 schema differs from code expectations; migration is blocked. "
            f"Structural differences: {details}"
        )
    return {
        "revision": LEGACY_REVISION,
        "public_catalog_tables_absent": True,
        "modeled_schema_matches": True,
        "check_constraints_match": True,
        "non_internal_public_triggers": 0,
        "user_data_rows_read": 0,
    }


def main() -> int:
    url = make_url(settings.database_url)
    if url.get_backend_name() != "postgresql" or not (url.host or "").lower().endswith(".neon.tech"):
        raise SystemExit("DATABASE_URL must target Neon PostgreSQL; refusing audit of another database.")
    result = audit_revision_40_schema(engine, expected_schema="public")
    print(
        "Read-only Neon audit passed: revision 20261112_40, modeled tables/columns/indexes/"
        "constraints/defaults match, public catalog tables are absent, and no public triggers exist."
    )
    print(
        "User data rows read: "
        f"{result['user_data_rows_read']}; no table data or credentials were emitted."
    )
    return 0


def _normalize_check(expression: str) -> str:
    return re.sub(r"\s+", "", expression).lower().strip("()")


if __name__ == "__main__":
    raise SystemExit(main())
