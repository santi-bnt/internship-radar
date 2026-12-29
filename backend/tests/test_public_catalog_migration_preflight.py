import pytest
from sqlalchemy import create_engine

from scripts import check_public_catalog_migration
from app.db import production_guard
from app.db.production_guard import require_production_catalog_database


def test_preflight_refuses_local_sqlite_as_neon(monkeypatch):
    local_engine = create_engine("sqlite://")
    monkeypatch.setattr(check_public_catalog_migration, "engine", local_engine)

    with pytest.raises(SystemExit, match="must target PostgreSQL/Neon"):
        check_public_catalog_migration.main([])

    local_engine.dispose()


def test_production_automation_guard_refuses_sqlite_even_if_present(monkeypatch):
    local_engine = create_engine("sqlite://")
    with pytest.raises(RuntimeError, match="requires Neon/PostgreSQL"):
        require_production_catalog_database(local_engine)
    local_engine.dispose()


def test_production_automation_guard_requires_revision_45_and_public_revalidation_schema(monkeypatch):
    import app.services.public_opportunity_catalog as catalog
    import app.services.public_opportunity_revalidation as revalidation
    import app.services.shared_opportunities as shared

    required_tables = {
        "alembic_version", "public_opportunities", "public_opportunity_tracking",
        "public_opportunity_evaluations", "public_opportunity_evaluation_jobs",
        "public_opportunity_revalidation_jobs",
    }
    revision = "20261228_45"

    class Result:
        def scalars(self):
            return self

        def all(self):
            return [revision]

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, _statement):
            return Result()

    class Engine:
        dialect = type("Dialect", (), {"name": "postgresql"})()

        def connect(self):
            return Connection()

    monkeypatch.setattr(
        production_guard,
        "inspect",
        lambda _engine: type("Inspector", (), {"get_table_names": lambda _self: list(required_tables)})(),
    )
    monkeypatch.setattr(catalog, "validate_public_catalog_schema", lambda _engine: None)
    monkeypatch.setattr(shared, "validate_tracking_schema", lambda _engine: None)
    monkeypatch.setattr(shared, "validate_evaluation_schema", lambda _engine: None)
    monkeypatch.setattr(revalidation, "revalidation_schema_problems", lambda _engine: [])

    require_production_catalog_database(Engine())
    revision = "20261227_44"
    with pytest.raises(RuntimeError, match="requires Alembic revision 20261228_45"):
        require_production_catalog_database(Engine())

    revision = "20261228_45"
    required_tables.remove("public_opportunity_revalidation_jobs")
    with pytest.raises(RuntimeError, match="persistent evaluation schema are incomplete"):
        require_production_catalog_database(Engine())
