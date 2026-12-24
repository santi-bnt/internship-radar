from pathlib import Path
import re

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from scripts import check_public_catalog_migration


ROOT = Path(__file__).parents[2]


def test_public_catalog_migration_is_manual_preflight_first_and_confirmed():
    workflow = (ROOT / ".github/workflows/database-migrations.yml").read_text(encoding="utf-8-sig")

    assert "  push:" not in workflow
    assert "default: preflight" in workflow
    assert "needs: preflight" in workflow
    assert "inputs.confirm_apply == 'yes' && inputs.backup_confirmed == 'yes'" in workflow
    assert 'python -m alembic upgrade "$TARGET_REVISION"' in workflow
    assert "20261223_42" in workflow
    assert "20261104_33" in workflow
    assert "Read-only Neon revision and schema audit" in workflow
    assert "inputs.mode == 'audit'" in workflow
    assert "scripts.dump_neon_schema_readonly" in workflow
    assert "verify_public_catalog_migration_clone" in workflow
    assert "TEST_PSQL_URL: postgresql://" in workflow
    assert 'psql "$TEST_PSQL_URL"' in workflow
    assert "image: postgres:18" in workflow
    assert "python -m alembic upgrade head" not in workflow


def test_migration_workflow_quotes_revision_and_confirmation_yaml_scalars():
    workflow = (ROOT / ".github/workflows/database-migrations.yml").read_text(encoding="utf-8-sig")
    target_input = re.search(
        r"(?ms)^      target_revision:\n(?P<body>.*?)(?=^      confirm_apply:)", workflow
    )
    assert target_input is not None
    target_values = target_input.group("body")
    assert re.search(r'^        default: "20261222_41"$', target_values, re.MULTILINE)
    assert re.findall(r'^          - "(202[0-9_]+)"$', target_values, re.MULTILINE) == [
        "20261104_33",
        "20261222_41",
        "20261223_42",
    ]

    confirmation_inputs = re.search(
        r"(?ms)^      confirm_apply:\n(?P<body>.*?)(?=^permissions:)", workflow
    )
    assert confirmation_inputs is not None
    confirmation_values = re.findall(
        r'^        default: "(yes|no)"$|^          - "(yes|no)"$',
        confirmation_inputs.group("body"),
        re.MULTILINE,
    )
    assert [next(value for value in pair if value) for pair in confirmation_values] == [
        "no",
        "no",
        "yes",
        "no",
        "no",
        "yes",
    ]


def test_public_catalog_automation_schedule_is_gated_and_migration_is_manual():
    workflow = (ROOT / ".github/workflows/scheduled-searches.yml").read_text(encoding="utf-8-sig")

    assert 'cron: "17 */6 * * *"' in workflow
    assert 'cron: "31 3 * * *"' in workflow
    assert 'cron: "47 9 * * *"' in workflow
    assert "vars.PUBLIC_AUTOMATION_VALIDATED == 'catalog-42-live-verified'" in workflow
    assert "vars.ENABLE_PUBLIC_AUTOMATION == 'true'" in workflow
    assert "default: no" in workflow
    assert "inputs.confirm_write == 'yes'" in workflow
    assert "catalog_sync" in workflow
    migration = (ROOT / ".github/workflows/database-migrations.yml").read_text(encoding="utf-8-sig")
    assert "  schedule:" not in migration


def test_public_catalog_migration_keeps_the_neon_40_lineage():
    migration = (
        ROOT
        / "backend/alembic/versions/20261222_41_public_opportunities.py"
    ).read_text(encoding="utf-8-sig")
    preflight = (ROOT / "backend/scripts/check_public_catalog_migration.py").read_text(encoding="utf-8-sig")

    assert 'down_revision = "20261112_40"' in migration
    assert '"20261104_33": {"20261101_32"}' in preflight
    assert '"20261222_41": {"20261104_33", "20261112_40"}' in preflight


def test_alembic_has_one_linear_head_through_revision_42():
    config = Config(str(ROOT / "backend/alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "backend/alembic"))
    scripts = ScriptDirectory.from_config(config)

    assert scripts.get_heads() == ["20261223_42"]
    expected_chain = {
        "20261109_34": "20261104_33",
        "20261110_35": "20261109_34",
        "20261110_36": "20261110_35",
        "20261110_37": "20261110_36",
        "20261112_38": "20261110_37",
        "20261112_39": "20261112_38",
        "20261112_40": "20261112_39",
        "20261222_41": "20261112_40",
        "20261223_42": "20261222_41",
    }
    for revision, parent in expected_chain.items():
        assert scripts.get_revision(revision).down_revision == parent


def test_preflight_accepts_schema_equivalent_revision_33_or_40_for_catalog():
    migration = (
        ROOT
        / "backend/alembic/versions/20261222_41_public_opportunities.py"
    ).read_text(encoding="utf-8-sig")
    discovery_migration = ROOT / "backend/alembic/versions/20261104_33_discovery_evidence.py"

    assert discovery_migration.exists()
    assert 'down_revision = "20261112_40"' in migration
    check = discovery_migration.read_text(encoding="utf-8-sig")
    assert "for row in bind.execute(sa.select(jobs)).mappings():" in check
    check_public_catalog_migration.require_expected_revision(["20261104_33"], "20261222_41")
    check_public_catalog_migration.require_expected_revision(["20261112_40"], "20261222_41")
    check_public_catalog_migration.require_expected_revision(["20261222_41"], "20261223_42")
    check_public_catalog_migration.require_expected_revision(["20261101_32"], "20261104_33")
    with pytest.raises(SystemExit, match="Revision 20261104_33 must run first.*backfills discovery evidence"):
        check_public_catalog_migration.require_expected_revision(["20261101_32"], "20261222_41")
    with pytest.raises(SystemExit, match="Detected Neon revision 20261222_41"):
        check_public_catalog_migration.require_expected_revision(["20261222_41"], "20261222_41")
    for revisions, target in (([], "20261223_42"), (["20261222_41", "other"], "20261223_42")):
        with pytest.raises(SystemExit, match="Detected Neon revision"):
            check_public_catalog_migration.require_expected_revision(revisions, target)


def test_tracking_migration_is_additive_and_owner_scoped():
    migration = (ROOT / "backend/alembic/versions/20261223_42_public_opportunity_tracking.py").read_text(encoding="utf-8-sig")
    assert 'down_revision = "20261222_41"' in migration
    assert 'UniqueConstraint("owner_user_id", "public_opportunity_id"' in migration
    assert 'ForeignKey("public_opportunities.id", ondelete="CASCADE")' in migration
    assert 'ForeignKey("jobs.id", ondelete="SET NULL")' in migration
