import pytest
from sqlalchemy import create_engine

from scripts import check_public_catalog_migration


def test_preflight_refuses_local_sqlite_as_neon(monkeypatch):
    local_engine = create_engine("sqlite://")
    monkeypatch.setattr(check_public_catalog_migration, "engine", local_engine)

    with pytest.raises(SystemExit, match="must target PostgreSQL/Neon"):
        check_public_catalog_migration.main()

    local_engine.dispose()
