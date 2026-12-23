from pathlib import Path

import pytest

from scripts import check_public_catalog_migration


ROOT = Path(__file__).parents[2]


def test_public_catalog_migration_is_manual_preflight_first_and_confirmed():
    workflow = (ROOT / ".github/workflows/database-migrations.yml").read_text(encoding="utf-8-sig")

    assert "  push:" not in workflow
    assert "default: preflight" in workflow
    assert "needs: preflight" in workflow
    assert "inputs.confirm_apply == 'yes' && inputs.backup_confirmed == 'yes'" in workflow
    assert "python -m alembic upgrade 20261222_41" in workflow
    assert "python -m alembic upgrade head" not in workflow


def test_public_catalog_automation_has_no_schedule_and_requires_confirmation():
    workflow = (ROOT / ".github/workflows/scheduled-searches.yml").read_text(encoding="utf-8-sig")

    assert "  schedule:" not in workflow
    assert "default: no" in workflow
    assert "inputs.confirm_write == 'yes'" in workflow
    assert "catalog_sync" in workflow


def test_public_catalog_migration_uses_official_discovery_head():
    migration = (
        ROOT
        / "backend/alembic/versions/20261222_41_public_opportunities.py"
    ).read_text(encoding="utf-8-sig")
    preflight = (ROOT / "backend/scripts/check_public_catalog_migration.py").read_text(encoding="utf-8-sig")

    assert 'down_revision = "20261104_33"' in migration
    assert 'EXPECTED = "20261104_33"' in preflight


def test_preflight_accepts_only_official_discovery_revision():
    migration = (
        ROOT
        / "backend/alembic/versions/20261222_41_public_opportunities.py"
    ).read_text(encoding="utf-8-sig")
    discovery_migration = ROOT / "backend/alembic/versions/20261104_33_discovery_evidence.py"

    assert discovery_migration.exists()
    assert 'down_revision = "20261104_33"' in migration
    check = discovery_migration.read_text(encoding="utf-8-sig")
    assert "for row in bind.execute(sa.select(jobs)).mappings():" in check
    check_public_catalog_migration.require_expected_revision(["20261104_33"])
    for incompatible in (["20261101_32"], ["20261222_41"], [], ["20261104_33", "other"]):
        with pytest.raises(SystemExit, match="Expected exactly revision 20261104_33"):
            check_public_catalog_migration.require_expected_revision(incompatible)
