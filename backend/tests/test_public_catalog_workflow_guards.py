from pathlib import Path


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


def test_public_catalog_migration_uses_destination_head_without_private_revisions():
    migration = (
        ROOT
        / "backend/alembic/versions/20261222_41_public_opportunities.py"
    ).read_text(encoding="utf-8-sig")
    preflight = (ROOT / "backend/scripts/check_public_catalog_migration.py").read_text(encoding="utf-8-sig")

    assert 'down_revision = "20261104_33"' in migration
    assert 'EXPECTED = "20261104_33"' in preflight
