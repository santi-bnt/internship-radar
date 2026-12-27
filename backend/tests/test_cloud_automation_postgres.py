"""End-to-end shared catalog, durable scoring, and API checks on isolated PostgreSQL."""
from __future__ import annotations

import asyncio
import os
from uuid import uuid4
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import Base, get_db
from app.db.production_guard import require_production_catalog_database
from app.main import app
from app.jobs import refresh
from app.models import (
    CompanySource,
    PublicOpportunity,
    PublicOpportunityEvaluation,
    PublicOpportunityEvaluationJob,
    PublicOpportunityTracking,
    ResumeProfile,
    UserProfile,
)
from app.security.identity import JOSHUA_EMAIL, JOSHUA_USER_ID
from app.services.public_opportunity_catalog import export_public_opportunities, import_public_opportunities
from app.services.public_opportunity_evaluations import enqueue_owner_evaluations, process_evaluation_batch
from app.sources.base import NormalizedJob
from conftest import security_headers


DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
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
        connection.execute(text("INSERT INTO alembic_version (version_num) VALUES ('20261226_43')"))
    require_production_catalog_database(engine)
    owner = settings.effective_primary_user_id
    other = JOSHUA_USER_ID
    automation_owner = f"cloud-automation-synthetic-{uuid4().hex}"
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
            db.execute(delete(ResumeProfile).where(ResumeProfile.user_id.in_([owner, other])))
            db.execute(delete(UserProfile).where(UserProfile.owner_user_id.in_([owner, other])))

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
                    owner_user_id=automation_owner, full_name="Neutral Automation",
                    degree="Not applicable", university="Not applicable", graduation_year=2099,
                    gpa=0, nationality="Not applicable", citizenship_country="Not applicable",
                    work_authorized_countries=[], countries_to_search=["Mexico", "United States", "Canada"],
                    skills=[], email_notifications=False,
                ),
                ResumeProfile(user_id=owner, skills_json=["C++", "Embedded Systems", "Python"], projects_json=[]),
                ResumeProfile(user_id=other, skills_json=["Design", "Research"], projects_json=[]),
                CompanySource(
                    owner_user_id=automation_owner, company="Synthetic Systems", source_type="official_ats",
                    source_identifier="cloud-test-source", source_url="https://jobs.example/",
                    registry_type="OFFICIAL_ATS", enabled=True, reference_only=False,
                ),
            ])
            source = db.scalar(select(CompanySource).where(CompanySource.owner_user_id == automation_owner))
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
            owner_queue = enqueue_owner_evaluations(db, owner)
            other_queue = enqueue_owner_evaluations(db, other)
            assert owner_queue["queued"] == other_queue["queued"] == 1
            queued_jobs = list(db.scalars(select(PublicOpportunityEvaluationJob).where(
                PublicOpportunityEvaluationJob.owner_user_id.in_([owner, other]),
                PublicOpportunityEvaluationJob.public_opportunity_id == row_id,
            )))
            assert len(queued_jobs) == 2 and all(job.status == "queued" for job in queued_jobs), [
                (job.owner_user_id, job.status, job.available_at.isoformat()) for job in queued_jobs
            ]
            processed = process_evaluation_batch(db, batch_size=2)
            assert processed["completed"] == 2, processed
            evaluations = list(db.scalars(select(PublicOpportunityEvaluation).where(
                PublicOpportunityEvaluation.public_opportunity_id == row_id,
                PublicOpportunityEvaluation.owner_user_id.in_([owner, other]),
            )))
            assert {item.owner_user_id for item in evaluations} == {owner, other}
            assert all(item.algorithm_version == "public-score-v3" for item in evaluations)
            assert all(item.score is not None for item in evaluations)
            db.commit()

        with TestClient(app, headers=security_headers()) as client:
            dashboard = client.get("/api/stats")
            page = client.get("/api/opportunities/page", params={"country": "Mexico", "q": "Synthetic Systems"})
            saved = client.post(f"/api/opportunities/{-row_id}/favorite", json={"favorite": True})
            owner_page = client.get("/api/opportunities/page", params={"q": "Synthetic Systems"})
        with TestClient(app, headers=security_headers(JOSHUA_EMAIL, subject=other)) as client:
            other_page = client.get("/api/opportunities/page", params={"q": "Synthetic Systems"})

        assert dashboard.status_code == page.status_code == owner_page.status_code == other_page.status_code == 200
        assert page.json()["total"] == 1
        assert page.json()["items"][0]["id"] == -row_id
        assert page.json()["items"][0]["country"] == "Mexico"
        assert saved.status_code == 200 and saved.json()["favorite"] is True
        assert owner_page.json()["items"][0]["favorite"] is True
        assert other_page.json()["items"][0]["favorite"] is False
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
