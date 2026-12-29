"""End-to-end shared catalog, durable scoring, and API checks on isolated PostgreSQL."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, create_engine, delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import Base, get_db
from app.db.production_guard import require_production_catalog_database
from app.main import app
from app.jobs import refresh
from app.models import (
    Application,
    CompanySource,
    PublicOpportunity,
    PublicOpportunityEvaluation,
    PublicOpportunityEvaluationJob,
    PublicOpportunityRevalidationJob,
    PublicOpportunityTracking,
    OpportunityTracking,
    Job,
    JobAnalysis,
    ResumeProfile,
    UserProfile,
)
from app.core.service_identity import AUTOMATION_SERVICE_USER_ID
from app.security.identity import JOSHUA_EMAIL, JOSHUA_USER_ID
from app.services.public_opportunity_catalog import export_public_opportunities, import_public_opportunities
from app.services.shared_opportunities import page_for_owner
from app.services.automation_identity import ensure_automation_identity
from app.services.public_opportunity_evaluations import enqueue_all_owners, process_evaluation_batch
from app.sources.base import NormalizedJob
from conftest import security_headers


DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
BACKEND_DIR = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    not DATABASE_URL,
    reason="requires isolated PostgreSQL; GitHub Actions supplies TEST_DATABASE_URL",
)


def test_discovery_catalog_import_durable_personal_scoring_and_opportunity_surfaces(monkeypatch):
    database_name = f"cloud_automation_{uuid4().hex}"
    admin_engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    with admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text(f'CREATE DATABASE "{database_name}"'))
    admin_engine.dispose()
    engine = create_engine(make_url(DATABASE_URL).set(database=database_name), pool_pre_ping=True)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)"))
        connection.execute(text("DELETE FROM alembic_version"))
        connection.execute(text("INSERT INTO alembic_version (version_num) VALUES ('20261228_45')"))
    require_production_catalog_database(engine)
    owner = settings.effective_primary_user_id
    other = JOSHUA_USER_ID
    automation_owner = AUTOMATION_SERVICE_USER_ID
    third = f"cloud-human-c-{uuid4().hex}"
    incomplete = f"cloud-incomplete-{uuid4().hex}"
    new_owner = f"cloud-human-new-{uuid4().hex}"
    source_key = "cloud-automation-postgres-integration"
    previous_override = app.dependency_overrides.get(get_db)

    def override_get_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        with Session(engine) as db:
            old_ids = select(PublicOpportunity.id).where(PublicOpportunity.source_key == source_key)
            db.execute(delete(PublicOpportunityEvaluationJob).where(PublicOpportunityEvaluationJob.public_opportunity_id.in_(old_ids)))
            db.execute(delete(PublicOpportunityEvaluation).where(PublicOpportunityEvaluation.public_opportunity_id.in_(old_ids)))
            db.execute(delete(PublicOpportunityTracking).where(PublicOpportunityTracking.public_opportunity_id.in_(old_ids)))
            db.execute(delete(PublicOpportunity).where(PublicOpportunity.source_key == source_key))
            db.execute(delete(ResumeProfile).where(ResumeProfile.user_id.in_([owner, other, third, incomplete, new_owner])))
            db.execute(delete(UserProfile).where(UserProfile.owner_user_id.in_([owner, other, third, incomplete, new_owner])))
            ensure_automation_identity(db)

            db.add_all([
                UserProfile(
                    owner_user_id=owner, full_name="Synthetic Profile A", degree="Engineering",
                    university="Test University", graduation_year=2028, gpa=3.8,
                    nationality="Mexican", citizenship_country="Mexico",
                    work_authorized_countries=["Mexico"], skills=["C++", "Embedded Systems", "Python"],
                ),
                UserProfile(
                    owner_user_id=other, full_name="Synthetic Profile B", degree="Arts",
                    university="Test University", graduation_year=2027, gpa=3.0,
                    nationality="Canadian", citizenship_country="Canada",
                    work_authorized_countries=["Canada"], skills=["Design", "Research"],
                ),
                UserProfile(
                    owner_user_id=third, full_name="Synthetic Profile C", degree="Computer Engineering",
                    university="Test University", graduation_year=2029, gpa=3.6,
                    nationality="Mexican", citizenship_country="Mexico",
                    work_authorized_countries=["Mexico"], skills=["Python", "Data Analysis"],
                ),
                UserProfile(
                    owner_user_id=incomplete, full_name="Incomplete Synthetic Profile",
                    degree="", university="", graduation_year=2029, gpa=3.0,
                    nationality="Synthetic",
                    skills=[], onboarding_status="INCOMPLETE",
                ),
                ResumeProfile(user_id=owner, skills_json=["C++", "Embedded Systems", "Python"], projects_json=[]),
                ResumeProfile(user_id=other, skills_json=["Design", "Research"], projects_json=[]),
                ResumeProfile(user_id=third, skills_json=["Python", "Data Analysis"], projects_json=[]),
                ResumeProfile(user_id=incomplete, skills_json=[], projects_json=[]),
                CompanySource(
                    owner_user_id=automation_owner, company="Synthetic Systems", source_type="official_ats",
                    source_identifier="cloud-test-source", source_url="https://jobs.example/",
                    registry_type="OFFICIAL_ATS", enabled=True, reference_only=False,
                ),
            ])
            source = db.scalar(select(CompanySource).where(
                CompanySource.owner_user_id == automation_owner,
                CompanySource.source_identifier == "cloud-test-source",
            ))
            assert source is not None

            discovered = NormalizedJob(
                external_id="synthetic-req-1", source_name="Synthetic Official ATS",
                source_url="https://jobs.example/", company="Synthetic Systems",
                title="Embedded Systems Intern", location="Guadalajara, Jalisco, Mexico", country="Mexico",
                remote_type="On-site", employment_type="Internship", duration="12 weeks",
                description="Public internship listing requiring C++, embedded systems, and Python.",
                requirements="C++ and embedded systems", preferred_qualifications="Python",
                apply_url="https://jobs.example/cloud-automation/synthetic-req-1",
                posting_url="https://jobs.example/cloud-automation/synthetic-req-1",
                application_url="https://jobs.example/cloud-automation/synthetic-req-1",
                application_url_source="OFFICIAL_ATS", application_url_status="DISCOVERED",
                application_url_last_verified_at=None, application_url_diagnostic="",
                posted_at=datetime.now(timezone.utc), official_apply_url="https://jobs.example/cloud-automation/synthetic-req-1",
                discovered_from_source="Synthetic Official ATS", official_status="unknown",
                verification_status="unverified",
            )

            class SyntheticAdapter:
                async def collect(self):
                    return [discovered]

            monkeypatch.setattr(refresh, "create_adapter", lambda *_args, **_kwargs: SyntheticAdapter())
            db.info["owner_user_id"] = automation_owner
            discovery_result = asyncio.run(refresh.refresh_all_sources(
                db, source_ids={source.id}, send_notifications=False,
            ))
            assert discovery_result["jobs_created"] == 1
            assert db.scalar(select(JobAnalysis.id).join(Job).where(Job.owner_user_id == automation_owner)) is None
            payload = export_public_opportunities(
                db, owner_user_id=automation_owner, enforce_automation_scope=True,
            )
            assert payload["count"] == 1 and payload["opportunities"][0]["status"] == "unknown"
            imported = import_public_opportunities(db, payload, deduplicate_cross_source=True)
            repeated_import = import_public_opportunities(db, payload, deduplicate_cross_source=True)
            row = db.scalar(select(PublicOpportunity).where(
                PublicOpportunity.source_key == "Synthetic Official ATS",
                PublicOpportunity.external_key == "synthetic-req-1",
            ))
            assert imported["total"] >= 1 and repeated_import["unchanged"] == 1 and row is not None
            row_id = row.id

            # The durable batch CLI uses an unscoped service session so it
            # can process each owner's isolated queue; discovery stays
            # scoped to its automation owner above.
            db.info.pop("owner_user_id", None)
            db.commit()
            clean_env = os.environ.copy()
            clean_env["DATABASE_URL"] = engine.url.render_as_string(hide_password=False)
            clean_env.pop("PYTHONPATH", None)
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "scripts.process_public_opportunity_evaluations",
                    "--batch-size",
                    "3",
                    "--max-batches",
                    "1",
                    "--enqueue-max-jobs",
                    "500",
                ],
                cwd=BACKEND_DIR,
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            assert completed.returncode == 0, (
                f"module entrypoint failed ({completed.returncode}); "
                "stderr omitted to keep database connection details out of test logs"
            )
            totals = json.loads(completed.stdout.strip().splitlines()[-1])
            assert totals["owners"] == 3 and totals["queued"] == 3, totals
            assert totals["claimed"] == 3 and totals["completed"] == 3, totals
            assert totals["failed"] == 0, totals
            db.expire_all()
            queued_jobs = list(db.scalars(select(PublicOpportunityEvaluationJob).where(
                PublicOpportunityEvaluationJob.owner_user_id.in_([owner, other, third, incomplete, automation_owner]),
                PublicOpportunityEvaluationJob.public_opportunity_id == row_id,
            )))
            assert len(queued_jobs) == 3 and all(job.status == "completed" for job in queued_jobs), [
                (job.owner_user_id, job.status, job.available_at.isoformat()) for job in queued_jobs
            ]
            evaluations = list(db.scalars(select(PublicOpportunityEvaluation).where(
                PublicOpportunityEvaluation.public_opportunity_id == row_id,
                PublicOpportunityEvaluation.owner_user_id.in_([owner, other, third, incomplete, automation_owner]),
            )))
            assert {item.owner_user_id for item in evaluations} == {owner, other, third}
            assert all(item.algorithm_version == "public-score-v3" for item in evaluations)
            assert all(item.score is not None for item in evaluations)
            assert len({item.score for item in evaluations}) > 1
            assert db.scalar(select(PublicOpportunityEvaluation.id).where(
                PublicOpportunityEvaluation.owner_user_id.in_([incomplete, automation_owner]),
            )) is None
            incomplete_projection = page_for_owner(db, incomplete, query="Synthetic Systems")
            assert incomplete_projection["items"][0]["fit_score"] is None
            assert incomplete_projection["items"][0]["profile_evaluation"]["calculation_status"] == "profile_incomplete"
            db.commit()

            # A user created after initial catalog import is picked up on the
            # next bounded evaluation run, without replaying completed users.
            db.add_all([
                UserProfile(
                    owner_user_id=new_owner, full_name="Late Synthetic User", degree="Electrical Engineering",
                    university="Test University", graduation_year=2030, gpa=3.4,
                    nationality="Mexican", skills=["Embedded Systems"],
                ),
                ResumeProfile(user_id=new_owner, skills_json=["Embedded Systems"], projects_json=[]),
            ])
            db.commit()
            next_queue = enqueue_all_owners(db, max_jobs=500)
            assert next_queue["queued"] == 1
            resumed = db.scalar(select(PublicOpportunityEvaluationJob).where(
                PublicOpportunityEvaluationJob.owner_user_id == new_owner,
                PublicOpportunityEvaluationJob.public_opportunity_id == row_id,
            ))
            assert resumed is not None
            resumed.status = "processing"
            resumed.lease_until = datetime.now(timezone.utc) - timedelta(minutes=1)
            db.commit()
            restart_result = process_evaluation_batch(db, batch_size=1)
            assert restart_result["completed"] == 1
            assert db.scalar(select(PublicOpportunityEvaluation.id).where(
                PublicOpportunityEvaluation.owner_user_id == new_owner,
                PublicOpportunityEvaluation.public_opportunity_id == row_id,
            )) is not None

        with TestClient(app, headers=security_headers()) as client:
            dashboard = client.get("/api/stats")
            page = client.get("/api/opportunities/page", params={"country": "Mexico", "q": "Synthetic Systems"})
            saved = client.post(f"/api/opportunities/{-row_id}/favorite", json={"favorite": True})
            noted = client.put(f"/api/opportunities/{-row_id}", json={
                "program": "Embedded Systems Intern",
                "organization": "Synthetic Systems",
                "official_url": "https://jobs.example/cloud-automation/synthetic-req-1",
                "notes": "private-note-for-owner-a",
                "favorite": True,
            })
            applied = client.post(f"/api/opportunities/{-row_id}/applied")
            owner_page = client.get("/api/opportunities/page", params={"q": "Synthetic Systems"})
        with TestClient(app, headers=security_headers(JOSHUA_EMAIL, subject=other)) as client:
            other_page = client.get("/api/opportunities/page", params={"q": "Synthetic Systems"})

        assert dashboard.status_code == page.status_code == owner_page.status_code == other_page.status_code == 200
        assert page.json()["total"] == 1
        assert page.json()["items"][0]["id"] == -row_id
        assert page.json()["items"][0]["country"] == "Mexico"
        assert saved.status_code == noted.status_code == applied.status_code == 200
        assert saved.json()["favorite"] is True
        assert owner_page.json()["items"][0]["favorite"] is True
        assert other_page.json()["items"][0]["favorite"] is False
        assert owner_page.json()["items"][0]["notes"] == "private-note-for-owner-a"
        assert other_page.json()["items"][0]["notes"] != "private-note-for-owner-a"
        with Session(engine) as db:
            applications = list(db.scalars(select(Application).where(Application.owner_user_id == owner)))
            other_applications = list(db.scalars(select(Application).where(Application.owner_user_id == other)))
            assert applications and not other_applications
        assert dashboard.json()["opportunity_catalog"]["total_unique"] >= 1
    finally:
        if previous_override is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous_override
        engine.dispose()
        cleanup_engine = create_engine(DATABASE_URL, pool_pre_ping=True)
        with cleanup_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)'))
        cleanup_engine.dispose()


def test_revision_44_migration_backfills_revalidation_without_changing_private_rows():
    from alembic import command
    from alembic.config import Config

    database_name = f"revalidation_migration_{uuid4().hex}"
    admin_engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    with admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text(f'CREATE DATABASE "{database_name}"'))
    admin_engine.dispose()
    engine = create_engine(make_url(DATABASE_URL).set(database=database_name), pool_pre_ping=True)
    revision44_table = "public_opportunity_revalidation_jobs"
    metadata = MetaData()
    for table in Base.metadata.tables.values():
        if table.name != revision44_table:
            table.to_metadata(metadata)
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        connection.execute(text("INSERT INTO alembic_version (version_num) VALUES ('20261226_43')"))

    personal_tables = [
        Base.metadata.tables[name]
        for name in ("user_profiles", "resume_profiles", "jobs", "applications", "opportunity_tracking")
    ]
    try:
        with Session(engine) as db:
            profile = UserProfile(
                owner_user_id="migration-personal-owner", full_name="Synthetic Private User",
                degree="Engineering", university="Private Fixture University", graduation_year=2028,
                gpa=3.4, nationality="Synthetic", skills=["Private fixture skill"],
            )
            resume = ResumeProfile(
                user_id="migration-personal-owner", full_name="Synthetic Private User",
                skills_json=[{"name": "Private fixture skill"}], projects_json=[{"name": "Private fixture project"}],
            )
            private_job = Job(
                owner_user_id="migration-personal-owner", source_name="Private fixture source",
                source_url="https://example.test/private-source", company="Private fixture company",
                title="Private fixture job", apply_url="https://example.test/private-job",
                raw_data_hash="private-hash", description="private description fixture",
            )
            db.add_all([profile, resume, private_job])
            db.flush()
            application = Application(
                owner_user_id="migration-personal-owner", job_id=private_job.id,
                company=private_job.company, notes="private application note", status="Saved",
            )
            private_tracking = OpportunityTracking(
                owner_user_id="migration-personal-owner", job_id=private_job.id,
                details={"favorite": True, "notes": "private favorite note"},
            )
            public = PublicOpportunity(
                source_key="migration-public-fixture", external_key="public-44-fixture",
                company="Public fixture company", title="Public fixture opportunity",
                description="Public description", location="Mexico", country="Mexico", category="job",
                official_url="https://example.test/public-44-fixture", status="unknown",
                evidence_source="", evidence_url="https://example.test/public-44-fixture",
                payload_hash="f" * 64,
            )
            db.add_all([application, private_tracking, public])
            db.commit()
            snapshots = {
                table.name: tuple(db.execute(select(table)).first())
                for table in personal_tables
            }
            public_id = public.id
            public_hash = public.payload_hash

        config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
        config.set_main_option("script_location", str(Path(__file__).parents[1] / "alembic"))
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "20261227_44")

        with Session(engine) as db:
            assert {
                table.name: tuple(db.execute(select(table)).first())
                for table in personal_tables
            } == snapshots
            checkpoint = db.scalar(select(PublicOpportunityRevalidationJob).where(
                PublicOpportunityRevalidationJob.public_opportunity_id == public_id,
            ))
            assert checkpoint is not None and checkpoint.opportunity_version == public_hash
            assert db.scalar(text("SELECT version_num FROM alembic_version")) == "20261227_44"
            orphan_count = db.scalar(text(
                "SELECT count(*) FROM public_opportunity_revalidation_jobs AS queue "
                "LEFT JOIN public_opportunities AS opportunity ON opportunity.id = queue.public_opportunity_id "
                "WHERE opportunity.id IS NULL"
            ))
            assert orphan_count == 0
    finally:
        engine.dispose()
        cleanup_engine = create_engine(DATABASE_URL, pool_pre_ping=True)
        with cleanup_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)'))
        cleanup_engine.dispose()
