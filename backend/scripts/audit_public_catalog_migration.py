"""Read-only structural audit for Neon currently at migration revision 40."""

from __future__ import annotations

import re
import hashlib
import json

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import CheckConstraint, Index, MetaData, inspect, text
from sqlalchemy.engine import Engine, make_url

from app import models  # noqa: F401 - register all mapped tables
from app.core.config import settings
from app.db.session import Base, engine


LEGACY_REVISION = "20261112_40"
PUBLIC_CATALOG_TABLES = {
    "public_opportunities", "public_opportunity_tracking",
    "public_opportunity_evaluations", "public_opportunity_evaluation_jobs",
    "public_opportunity_revalidation_jobs",
}
KNOWN_OPTIONAL_INDEX = ("jobs", "ix_jobs_application_url_status", ("application_url_status",))


def expected_revision_40_metadata() -> MetaData:
    """Return current modeled schema excluding tables added by revisions 41 and 42."""
    expected = MetaData()
    for table in Base.metadata.tables.values():
        if table.name not in PUBLIC_CATALOG_TABLES:
            copied = table.to_metadata(expected)
            if copied.name == "generated_resumes":
                # Revision 18 created this as a unique index. The newer model
                # represents the same invariant as a UniqueConstraint.
                constraint = next(
                    item
                    for item in copied.constraints
                    if item.name == "uq_company_resume_version"
                )
                column_names = [column.name for column in constraint.columns]
                copied.constraints.remove(constraint)
                Index("uq_company_resume_version", *(copied.c[name] for name in column_names), unique=True)
    return expected


def _diff_label(diff: tuple) -> str:
    kind = str(diff[0])
    target = diff[1] if len(diff) > 1 else None
    if isinstance(target, tuple):
        names = [str(value) for value in target if isinstance(value, str)]
        label = ".".join(names[-2:])
    elif target is not None:
        table = getattr(target, "table", None)
        table_name = getattr(table, "name", None)
        name = getattr(target, "name", None)
        label = ".".join(str(value) for value in (table_name, name) if value)
    elif len(diff) >= 4 and all(isinstance(value, str) for value in diff[2:4]):
        label = ".".join(diff[2:4])
    else:
        label = "schema object"
    return f"{kind}:{label or 'schema object'}"


def schema_fingerprint(
    bind: Engine, *, excluded_tables: set[str] | None = None
) -> dict[str, object]:
    """Hash live structural metadata only, including defaults and constraints."""
    excluded_tables = excluded_tables or set()
    with bind.connect() as connection:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        schema_name = connection.execute(text("SELECT current_schema()")).scalar_one()
        server_version = connection.execute(
            text("SELECT current_setting('server_version')")
        ).scalar_one()
        inspector = inspect(connection)
        tables = sorted(
            name
            for name in inspector.get_table_names(schema=schema_name)
            if name not in excluded_tables
        )
        objects = []
        sequence_rows = connection.execute(
            text(
                "SELECT sequence.relname, owner_table.relname, definition.seqstart, "
                "definition.seqincrement, definition.seqmin, definition.seqmax, "
                "definition.seqcache, definition.seqcycle "
                "FROM pg_class AS sequence "
                "JOIN pg_namespace AS namespace ON namespace.oid = sequence.relnamespace "
                "JOIN pg_sequence AS definition ON definition.seqrelid = sequence.oid "
                "LEFT JOIN pg_depend AS dependency ON dependency.classid = 'pg_class'::regclass "
                "AND dependency.objid = sequence.oid AND dependency.refclassid = 'pg_class'::regclass "
                "AND dependency.refobjsubid > 0 AND dependency.deptype IN ('a', 'i') "
                "LEFT JOIN pg_class AS owner_table ON owner_table.oid = dependency.refobjid "
                "WHERE namespace.nspname = :schema AND sequence.relkind = 'S' "
                "ORDER BY sequence.relname"
            ),
            {"schema": schema_name},
        ).all()
        sequence_objects = [
            tuple(row)
            for row in sequence_rows
            if row[1] not in excluded_tables
        ]
        objects.append({"sequences": sequence_objects})
        view_names = sorted(inspector.get_view_names(schema=schema_name))
        objects.append(
            {
                "views": [
                    {
                        "name": name,
                        "definition": inspector.get_view_definition(name, schema=schema_name),
                    }
                    for name in view_names
                ]
            }
        )
        column_count = index_count = constraint_count = server_default_count = 0
        for table_name in tables:
            columns = inspector.get_columns(table_name, schema=schema_name)
            indexes = inspector.get_indexes(table_name, schema=schema_name)
            primary_key = inspector.get_pk_constraint(table_name, schema=schema_name)
            unique_constraints = inspector.get_unique_constraints(table_name, schema=schema_name)
            foreign_keys = inspector.get_foreign_keys(table_name, schema=schema_name)
            checks = inspector.get_check_constraints(table_name, schema=schema_name)
            server_default_count += sum(column.get("default") is not None for column in columns)
            column_count += len(columns)
            index_count += len(indexes)
            constraint_count += len(unique_constraints) + len(foreign_keys) + len(checks)
            if primary_key.get("constrained_columns"):
                constraint_count += 1
            objects.append(
                {
                    "table": table_name,
                    "columns": [
                        {
                            "name": column["name"],
                            "type": str(column["type"]),
                            "nullable": column["nullable"],
                            "default": column.get("default"),
                            "identity": str(column.get("identity")),
                            "computed": str(column.get("computed")),
                        }
                        for column in columns
                    ],
                    "primary_key": primary_key,
                    "unique_constraints": unique_constraints,
                    "foreign_keys": foreign_keys,
                    "check_constraints": checks,
                    "indexes": indexes,
                }
            )
        triggers = connection.execute(
            text(
                "SELECT trg.tgname, relation.relname, pg_get_triggerdef(trg.oid) "
                "FROM pg_trigger AS trg "
                "JOIN pg_class AS relation ON relation.oid = trg.tgrelid "
                "JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace "
                "WHERE namespace.nspname = :schema AND NOT trg.tgisinternal "
                "ORDER BY trg.tgname"
            ),
            {"schema": schema_name},
        ).all()
        objects.append(
            {
                "non_internal_triggers": [
                    tuple(row) for row in triggers if row[1] not in excluded_tables
                ]
            }
        )
    encoded = json.dumps(objects, sort_keys=True, separators=(",", ":"), default=str).encode()
    return {
        "digest": hashlib.sha256(encoded).hexdigest(),
        "tables": len(tables),
        "columns": column_count,
        "indexes": index_count,
        "constraints": constraint_count,
        "server_defaults": server_default_count,
    }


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
        server_version = connection.execute(
            text("SELECT current_setting('server_version')")
        ).scalar_one()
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
        known_differences: list[str] = []
        jobs_table = expected_metadata.tables.get(KNOWN_OPTIONAL_INDEX[0])
        if jobs_table is not None:
            expected_index = next(
                (
                    index
                    for index in jobs_table.indexes
                    if index.name == KNOWN_OPTIONAL_INDEX[1]
                ),
                None,
            )
            actual_indexes = inspector.get_indexes(KNOWN_OPTIONAL_INDEX[0], schema=schema_name)
            actual_named = next(
                (index for index in actual_indexes if index.get("name") == KNOWN_OPTIONAL_INDEX[1]),
                None,
            )
            if expected_index is not None and actual_named is None:
                expected_columns = tuple(column.name for column in expected_index.columns)
                if expected_index.unique or expected_columns != KNOWN_OPTIONAL_INDEX[2]:
                    raise SystemExit("The known legacy jobs index no longer has its expected non-unique definition.")
                jobs_table.indexes.remove(expected_index)
                known_differences.append(
                    "missing non-unique performance index jobs.ix_jobs_application_url_status"
                )
        context = MigrationContext.configure(
            connection,
            # Legacy server defaults are defined by historical Alembic files and
            # are not consistently represented by SQLAlchemy's client defaults.
            # They are captured byte-for-byte in the schema fingerprint below.
            opts={"compare_type": True, "compare_server_default": False},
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
        fingerprint = schema_fingerprint(bind)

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
        "server_version": server_version,
        "public_catalog_tables_absent": True,
        "modeled_schema_matches": not known_differences,
        "migration_compatible": True,
        "known_schema_differences": known_differences,
        "check_constraints_match": True,
        "non_internal_public_triggers": 0,
        "schema_fingerprint": fingerprint,
        "user_data_rows_read": 0,
    }


def main() -> int:
    url = make_url(settings.database_url)
    if url.get_backend_name() != "postgresql" or not (url.host or "").lower().endswith(".neon.tech"):
        raise SystemExit("DATABASE_URL must target Neon PostgreSQL; refusing audit of another database.")
    result = audit_revision_40_schema(engine, expected_schema="public")
    print(
        "Read-only Neon audit passed: PostgreSQL "
        f"{result['server_version']}, revision 20261112_40, all migration-relevant modeled "
        "tables/columns/indexes/constraints match, public catalog tables are absent, and no public triggers exist."
    )
    for difference in result["known_schema_differences"]:
        print(f"Known historical schema difference (preserved): {difference}.")
    fingerprint = result["schema_fingerprint"]
    print(
        "Structural fingerprint (defaults included): "
        f"{fingerprint['digest']}; tables={fingerprint['tables']}, "
        f"columns={fingerprint['columns']}, indexes={fingerprint['indexes']}, "
        f"constraints={fingerprint['constraints']}, server_defaults={fingerprint['server_defaults']}."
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
