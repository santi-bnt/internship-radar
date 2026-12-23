from sqlalchemy import inspect, text

from app.db.session import engine

EXPECTED = "20261104_33"


def require_expected_revision(revisions: list[str]) -> None:
    if revisions != [EXPECTED]:
        raise SystemExit(f"Expected exactly revision {EXPECTED}; refusing migration")


def main() -> int:
    # app.db.session has a local SQLite fallback for development. A missing or
    # misconfigured GitHub secret must never make this command appear to have
    # preflighted Neon, so require PostgreSQL before inspecting anything.
    if engine.dialect.name != "postgresql":
        raise SystemExit("DATABASE_URL must target PostgreSQL/Neon; refusing a local SQLite preflight")

    inspector = inspect(engine)
    if "alembic_version" not in inspector.get_table_names():
        raise SystemExit("No Alembic revision exists; refusing historical initialization")
    with engine.connect() as connection:
        revisions = connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
    require_expected_revision(revisions)
    if "public_opportunities" in inspector.get_table_names():
        raise SystemExit("public_opportunities already exists; inspect it instead of rerunning migration")
    if engine.dialect.name == "postgresql":
        with engine.connect() as connection:
            can_create = connection.execute(text("SELECT has_schema_privilege(current_user, 'public', 'CREATE')")).scalar_one()
        if not can_create:
            raise SystemExit("Neon role lacks CREATE on public schema")
    print("Preconditions pass: exact predecessor revision, target table absent, required DDL permission present.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
