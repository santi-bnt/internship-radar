import pytest
from sqlalchemy import create_engine

from scripts import check_public_catalog_migration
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
