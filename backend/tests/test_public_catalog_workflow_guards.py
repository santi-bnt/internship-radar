import json
import os
import re
import subprocess
import sys
from pathlib import Path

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
    assert "20261226_43" in workflow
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
    assert re.search(r'^        default: "20261228_45"$', target_values, re.MULTILINE)
    assert re.findall(r'^          - "(202[0-9_]+)"$', target_values, re.MULTILINE) == [
        "20261104_33",
        "20261222_41",
        "20261223_42",
        "20261226_43",
        "20261227_44",
        "20261228_45",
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
    assert "vars.PUBLIC_AUTOMATION_VALIDATED == 'catalog-45-unified-scoring-ready'" in workflow
    assert "require_production_catalog_database(engine)" in workflow
    assert "catalog-44-multiuser-automation-ready" not in workflow
    assert workflow.index("Require revision 45 before any scheduled or manually confirmed task") < workflow.index("Import allowlisted public catalog")
    assert "vars.ENABLE_PUBLIC_AUTOMATION == 'true'" in workflow
    assert 'default: "no"' in workflow
    assert "inputs.confirm_write == 'yes'" in workflow
    assert "catalog_sync" in workflow
    assert "revalidate_public" in workflow
    automate = re.search(r"(?ms)^  automate:\n(?P<body>.*?)(?=^  legacy_manual:)", workflow)
    assert automate is not None
    assert "secrets.PRIMARY_USER_ID" not in automate.group("body")
    assert "secrets.AUTOMATION_USER_ID" not in automate.group("body")
    assert "scripts.revalidate_public_opportunities" in automate.group("body")
    migration = (ROOT / ".github/workflows/database-migrations.yml").read_text(encoding="utf-8-sig")
    assert "  schedule:" not in migration


def test_yes_no_workflow_dispatch_values_are_quoted_in_every_active_workflow():
    workflow_files = sorted((ROOT / ".github/workflows").glob("*.yml"))
    assert workflow_files
    unquoted = []
    for workflow_path in workflow_files:
        for line_number, line in enumerate(
            workflow_path.read_text(encoding="utf-8-sig").splitlines(), start=1
        ):
            if re.match(r"^\s*(?:default:\s*|[-]\s+)(?:yes|no)\s*(?:#.*)?$", line):
                unquoted.append(f"{workflow_path.name}:{line_number}")
    assert not unquoted, f"Unquoted yes/no workflow scalar(s): {', '.join(unquoted)}"

    workflow = (ROOT / ".github/workflows/scheduled-searches.yml").read_text(
        encoding="utf-8-sig"
    )
    confirmation_input = re.search(
        r"(?ms)^      confirm_write:\n(?P<body>.*?)(?=^\s{0,2}permissions:)",
        workflow,
    )
    assert confirmation_input is not None
    values = re.findall(
        r'^\s+(?:default:\s+"(yes|no)"|[-]\s+"(yes|no)")\s*$',
        confirmation_input.group("body"),
        re.MULTILINE,
    )
    assert [next(value for value in pair if value) for pair in values] == ["no", "no", "yes"]


def test_catalog_sync_manual_dispatch_does_not_enable_scheduled_or_legacy_jobs():
    workflow = (ROOT / ".github/workflows/scheduled-searches.yml").read_text(
        encoding="utf-8-sig"
    )
    automate = re.search(r"(?ms)^  automate:\n(?P<body>.*?)(?=^  legacy_manual:)", workflow)
    legacy = re.search(r"(?ms)^  legacy_manual:\n(?P<body>.*)", workflow)
    assert automate is not None and legacy is not None
    automate_allowlist = re.search(
        r"contains\(fromJSON\('([^']+)'\), inputs\.task\)", automate.group("body")
    )
    legacy_allowlist = re.search(
        r"contains\(fromJSON\('([^']+)'\), inputs\.task\)", legacy.group("body")
    )
    assert automate_allowlist is not None and legacy_allowlist is not None
    assert "catalog_sync" in json.loads(automate_allowlist.group(1))
    assert "catalog_sync" not in json.loads(legacy_allowlist.group(1))
    assert "github.event_name == 'schedule'" in automate.group("body")
    assert "vars.PUBLIC_AUTOMATION_VALIDATED == 'catalog-45-unified-scoring-ready'" in automate.group("body")
    assert "require_production_catalog_database(engine)" in automate.group("body")
    assert "vars.ENABLE_PUBLIC_AUTOMATION == 'true'" in automate.group("body")
    schedule_mapping = automate.group("body").split(
        'case "${{ github.event.schedule }}"', maxsplit=1
    )[1].split("esac", maxsplit=1)[0]
    scheduled_tasks = re.findall(r'task="([^"]+)"', schedule_mapping)
    assert scheduled_tasks == ["high_priority", "general", "verification"]
    assert "catalog_sync" not in scheduled_tasks
    assert (
        "steps.selected.outputs.task == 'catalog_sync' || "
        "steps.selected.outputs.task == 'general'"
    ) in automate.group("body")
    assert "steps.selected.outputs.task == 'high_priority'" in automate.group("body")
    assert "steps.selected.outputs.task == 'general'" in automate.group("body")
    assert "steps.selected.outputs.task == 'verification'" in automate.group("body")
    assert "if: steps.selected.outputs.task != 'catalog_sync'" in automate.group("body")
    assert "if: inputs.task == 'catalog_sync'" not in legacy.group("body")
    assert "python -m scripts.process_public_opportunity_evaluations --batch-size 100 --max-batches 5" in automate.group("body")
    assert "cancel-in-progress: false" in workflow


def test_scheduled_discovery_uses_scoped_managed_search_without_database_initialization():
    search_runs = (ROOT / "backend/app/services/search_runs.py").read_text(encoding="utf-8-sig")
    refresh = (ROOT / "backend/app/jobs/refresh.py").read_text(encoding="utf-8-sig")
    workflow = (ROOT / ".github/workflows/scheduled-searches.yml").read_text(encoding="utf-8-sig")
    assert 'run_managed_search("general", "cron")' in (ROOT / "backend/app/jobs/search_general.py").read_text(encoding="utf-8-sig")
    assert 'run_managed_search("high_priority", "cron")' in (ROOT / "backend/app/jobs/search_high_priority.py").read_text(encoding="utf-8-sig")
    assert "verify_migrated_database_for_automation()" in search_runs
    assert "owner_user_id=run.owner_user_id" in search_runs
    assert "CompanySource.owner_user_id == scope_owner" in refresh
    assert "UserProfile).where(UserProfile.owner_user_id == scope_owner" in refresh
    assert "init_db()" not in workflow
    assert "alembic upgrade" not in workflow


def test_memory_soak_workflow_runs_pr_smoke_and_keeps_manual_full_mode_isolated():
    workflow = (ROOT / ".github/workflows/render-free-memory-soak.yml").read_text(encoding="utf-8-sig")
    assert "  schedule:" not in workflow
    assert "  push:" not in workflow
    assert "  pull_request:" in workflow
    assert "workflow_dispatch:" in workflow
    assert 'options: ["no", "yes"]' in workflow
    assert "inputs.confirm_isolated_postgres == 'yes'" in workflow
    assert "github.event_name == 'pull_request' || inputs.confirm_isolated_postgres == 'yes'" in workflow
    assert "github.event_name == 'pull_request' && 'smoke' || inputs.test_mode" in workflow
    assert "image: postgres:16" in workflow
    assert "--memory=512m" in (ROOT / "backend/scripts/render_memory_soak.py").read_text(encoding="utf-8")
    assert "container_database_url()" in (ROOT / "backend/scripts/render_memory_soak.py").read_text(encoding="utf-8")
    assert "neon.tech" not in workflow
    assert "secrets." not in workflow


def test_opportunity_surface_pr_checks_use_only_isolated_postgres_and_no_schedules():
    workflow = (ROOT / ".github/workflows/public-catalog-migration-tests.yml").read_text(encoding="utf-8-sig")
    assert "  pull_request:" in workflow
    assert "  schedule:" not in workflow
    assert "  workflow_dispatch:" not in workflow
    assert "image: postgres:18" in workflow
    assert "TEST_DATABASE_URL: postgresql+psycopg://postgres:postgres@localhost:5432/internship_radar_test" in workflow
    assert "TEST_PSQL_URL: postgresql://postgres:postgres@localhost:5432/internship_radar_test" in workflow
    assert "secrets.DATABASE_URL" not in workflow
    assert "tests/test_public_opportunity_catalog.py" in workflow
    assert "npm test" in workflow and "npm run lint" in workflow
    assert "npm run build" in workflow and "npm run typecheck" in workflow
def test_public_catalog_migration_keeps_the_neon_40_lineage():
    migration = (
        ROOT
        / "backend/alembic/versions/20261222_41_public_opportunities.py"
    ).read_text(encoding="utf-8-sig")
    preflight = (ROOT / "backend/scripts/check_public_catalog_migration.py").read_text(encoding="utf-8-sig")

    assert 'down_revision = "20261112_40"' in migration
    assert '"20261104_33": {"20261101_32"}' in preflight
    assert '"20261222_41": {"20261104_33", "20261112_40"}' in preflight


def test_alembic_has_one_linear_head_through_revision_45():
    config = Config(str(ROOT / "backend/alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "backend/alembic"))
    scripts = ScriptDirectory.from_config(config)

    assert scripts.get_heads() == ["20261228_45"]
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
        "20261226_43": "20261223_42",
        "20261227_44": "20261226_43",
        "20261228_45": "20261227_44",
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
    check_public_catalog_migration.require_expected_revision(["20261223_42"], "20261226_43")
    check_public_catalog_migration.require_expected_revision(["20261226_43"], "20261227_44")
    check_public_catalog_migration.require_expected_revision(["20261227_44"], "20261228_45")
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


def test_evaluation_batch_workflow_is_manual_confirmed_serialized_and_not_scheduled():
    workflow = (ROOT / ".github/workflows/public-opportunity-evaluations.yml").read_text(encoding="utf-8-sig")
    assert "workflow_dispatch:" in workflow
    assert "schedule:" not in workflow
    assert 'default: "no"' in workflow
    assert "inputs.confirm_write == 'yes'" in workflow
    assert "cancel-in-progress: false" in workflow
    assert "secrets.DATABASE_URL" in workflow
    assert "public_opportunity_evaluation_jobs" in workflow
    assert "20261228_45" in workflow
    assert "python -m scripts.process_public_opportunity_evaluations" in workflow
    assert "scripts/process_public_opportunity_evaluations.py" not in workflow


def test_evaluation_processor_workflows_use_module_entrypoint_from_backend():
    for filename in ("scheduled-searches.yml", "public-opportunity-evaluations.yml"):
        workflow = (ROOT / ".github/workflows" / filename).read_text(encoding="utf-8-sig")
        assert "working-directory: backend" in workflow
        assert "python -m scripts.process_public_opportunity_evaluations" in workflow
        assert "python scripts/process_public_opportunity_evaluations.py" not in workflow


def test_evaluation_processor_module_imports_without_local_pythonpath():
    clean_env = os.environ.copy()
    clean_env.pop("PYTHONPATH", None)
    completed = subprocess.run(
        [sys.executable, "-m", "scripts.process_public_opportunity_evaluations", "--help"],
        cwd=ROOT / "backend",
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, "module help invocation failed without PYTHONPATH"
    assert "--batch-size" in completed.stdout
    assert "--max-batches" in completed.stdout


def test_scoring_queue_audit_is_manual_read_only_and_uses_only_database_url_secret():
    workflow_path = ROOT / ".github/workflows/read-only-scoring-queue-audit.yml"
    workflow = workflow_path.read_text(encoding="utf-8-sig")
    script = (ROOT / "backend/scripts/audit_public_evaluation_queue_readonly.py").read_text(
        encoding="utf-8-sig"
    )
    assert "workflow_dispatch:" in workflow
    assert "schedule:" not in workflow and "push:" not in workflow and "pull_request:" not in workflow
    assert "permissions:\n  contents: read" in workflow
    assert "DATABASE_URL: ${{ secrets.DATABASE_URL }}" in workflow
    assert "secrets." not in workflow.replace("secrets.DATABASE_URL", "")
    assert "python -m scripts.audit_public_evaluation_queue_readonly" in workflow
    assert "SET TRANSACTION READ ONLY" in script
    assert "SET LOCAL statement_timeout" in script
    assert 'EXPECTED_REVISION = "20261228_45"' in script
    assert "process_evaluation_batch" not in script
    assert "enqueue_owner_evaluations" not in script
    assert "enqueue_all_owners" not in script
    assert "init_db" not in script
    assert "from alembic" not in script and "command.upgrade" not in script


def test_persistent_evaluation_migration_is_additive_after_tracking():
    migration = (ROOT / "backend/alembic/versions/20261226_43_persistent_public_evaluations.py").read_text(encoding="utf-8-sig")
    assert 'down_revision = "20261223_42"' in migration
    assert 'UniqueConstraint("owner_user_id", "public_opportunity_id"' in migration
    assert 'ForeignKey("public_opportunities.id", ondelete="CASCADE")' in migration
    assert "profile_version" in migration and "opportunity_version" in migration and "algorithm_version" in migration
    assert "lease_until" in migration and "attempts" in migration and "last_error_code" in migration
    assert "DELETE FROM" not in migration and "UPDATE jobs" not in migration
