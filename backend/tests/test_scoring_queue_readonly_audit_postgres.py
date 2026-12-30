"""Read-only scoring queue audit contract on isolated PostgreSQL."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.db.session import Base
from app.models import (
    Job,
    PublicOpportunity,
    PublicOpportunityEvaluation,
    PublicOpportunityEvaluationJob,
    ResumeProfile,
    UserProfile,
)
from app.services.public_opportunity_evaluations import (
    ALGORITHM_VERSION,
    private_opportunity_version,
    profile_version,
)
from scripts.audit_public_evaluation_queue_readonly import audit_connection, audit_database


DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL,
    reason="requires isolated PostgreSQL; GitHub Actions supplies TEST_DATABASE_URL",
)


def test_read_only_audit_reports_aggregate_versions_progress_and_write_block():
    database_name = f"scoring_audit_{uuid4().hex}"
    admin_engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    with admin_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text(f'CREATE DATABASE "{database_name}"'))
    admin_engine.dispose()
    engine = create_engine(make_url(DATABASE_URL).set(database=database_name), pool_pre_ping=True)
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    owner_a, owner_b, incomplete_owner = "audit-private-a", "audit-private-b", "audit-private-incomplete"
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
            connection.execute(text("INSERT INTO alembic_version (version_num) VALUES ('20261228_45')"))
        with Session(engine) as db:
            profiles = [
                UserProfile(
                    owner_user_id=owner, full_name="PRIVATE_FIXTURE_NAME", degree="Engineering",
                    university="PRIVATE_FIXTURE_UNIVERSITY", graduation_year=2028, gpa=3.5,
                    nationality="Synthetic", skills=["PRIVATE_FIXTURE_SKILL"],
                )
                for owner in (owner_a, owner_b)
            ]
            profiles.append(UserProfile(
                owner_user_id=incomplete_owner, full_name="PRIVATE_FIXTURE_INCOMPLETE",
                degree="", university="", graduation_year=2028, gpa=3.0, nationality="Synthetic",
                skills=[], onboarding_status="INCOMPLETE",
            ))
            resumes = [
                ResumeProfile(user_id=owner, skills_json=["PRIVATE_FIXTURE_SKILL"], projects_json=[])
                for owner in (owner_a, owner_b)
            ]
            private_jobs = [
                Job(
                    owner_user_id=owner, source_name="audit-fixture",
                    source_url=f"https://example.test/private-audit/{index}",
                    company=f"Synthetic private company {index}", title=f"Synthetic private role {index}",
                    country="Mexico", location="Synthetic location", status="saved",
                    company_priority_bonus=0.0,  # Match the persisted Float type before computing the fixture hash.
                    description="Synthetic private opportunity for read-only scoring audit.",
                    apply_url=f"https://example.test/private-audit/apply/{index}",
                    raw_data_hash=f"audit-private-{index}",
                )
                for index, owner in enumerate((owner_a, owner_b))
            ]
            opportunities = [
                PublicOpportunity(
                    source_key="audit-fixture", external_key=f"public-{index}",
                    company="Synthetic public company", title=f"Synthetic role {index}",
                    description="Synthetic public description", location="Synthetic location",
                    country="Mexico", category="job", official_url=f"https://example.test/audit/{index}",
                    status="open" if index == 0 else "unknown", evidence_source="official" if index == 0 else "",
                    evidence_url=f"https://example.test/audit/{index}" if index == 0 else "",
                    evidence_checked_at=now - timedelta(hours=1) if index == 0 else None,
                    payload_hash=f"{index + 1:064x}",
                )
                for index in range(3)
            ]
            db.add_all([*profiles, *resumes, *private_jobs, *opportunities])
            db.flush()
            profiles_by_owner = {item.owner_user_id: item for item in profiles}
            resumes_by_owner = {item.user_id: item for item in resumes}
            versions = {
                owner: profile_version(profiles_by_owner[owner], resumes_by_owner[owner])
                for owner in (owner_a, owner_b)
            }
            private_versions = {job.id: private_opportunity_version(job) for job in private_jobs}
            current_opportunity = opportunities[0]
            expired_opportunity = opportunities[1]
            stale_opportunity = opportunities[2]
            db.add_all([
                PublicOpportunityEvaluation(
                    owner_user_id=owner_a, public_opportunity_id=current_opportunity.id,
                    profile_version=versions[owner_a], opportunity_version=current_opportunity.payload_hash,
                    algorithm_version=ALGORITHM_VERSION, score=50, eligibility_status="UNKNOWN",
                    recommendation="Review", result={}, evaluated_at=now,
                    valid_until=now + timedelta(days=1),
                ),
                PublicOpportunityEvaluation(
                    owner_user_id=owner_a, public_opportunity_id=expired_opportunity.id,
                    profile_version=versions[owner_a], opportunity_version=expired_opportunity.payload_hash,
                    algorithm_version=ALGORITHM_VERSION, score=50, eligibility_status="UNKNOWN",
                    recommendation="Review", result={}, evaluated_at=now - timedelta(days=2),
                    valid_until=now - timedelta(seconds=1),
                ),
                PublicOpportunityEvaluation(
                    owner_user_id=owner_b, public_opportunity_id=stale_opportunity.id,
                    profile_version="stale-profile-version", opportunity_version="stale-opportunity-version",
                    algorithm_version="public-score-v2", score=50, eligibility_status="UNKNOWN",
                    recommendation="Review", result={}, evaluated_at=now - timedelta(days=2),
                    valid_until=None,
                ),
                PublicOpportunityEvaluation(
                    owner_user_id=owner_a, job_id=private_jobs[0].id,
                    profile_version=versions[owner_a], opportunity_version=private_versions[private_jobs[0].id],
                    algorithm_version=ALGORITHM_VERSION, score=67, eligibility_status="ELIGIBLE",
                    recommendation="Review", result={"synthetic": True}, evaluated_at=now,
                    valid_until=now + timedelta(days=1),
                ),
                PublicOpportunityEvaluation(
                    owner_user_id=owner_b, job_id=private_jobs[1].id,
                    profile_version=versions[owner_b], opportunity_version="stale-private-opportunity-version",
                    algorithm_version=ALGORITHM_VERSION, score=40, eligibility_status="UNKNOWN",
                    recommendation="Review", result={"synthetic": True}, evaluated_at=now,
                    valid_until=now + timedelta(days=1),
                ),
                PublicOpportunityEvaluationJob(
                    owner_user_id=owner_a, public_opportunity_id=current_opportunity.id,
                    profile_version=versions[owner_a], opportunity_version=current_opportunity.payload_hash,
                    algorithm_version=ALGORITHM_VERSION, status="completed", attempts=1,
                    available_at=now, created_at=now, updated_at=now,
                ),
                PublicOpportunityEvaluationJob(
                    owner_user_id=owner_a, public_opportunity_id=expired_opportunity.id,
                    profile_version=versions[owner_a], opportunity_version=expired_opportunity.payload_hash,
                    algorithm_version=ALGORITHM_VERSION, status="processing", attempts=1,
                    available_at=now, lease_until=now - timedelta(seconds=1), created_at=now, updated_at=now,
                ),
                PublicOpportunityEvaluationJob(
                    owner_user_id=owner_b, public_opportunity_id=stale_opportunity.id,
                    profile_version="stale-profile-version", opportunity_version="stale-opportunity-version",
                    algorithm_version="public-score-v2", status="queued", attempts=1,
                    available_at=now, created_at=now, updated_at=now,
                ),
                PublicOpportunityEvaluationJob(
                    owner_user_id=owner_a, public_opportunity_id=stale_opportunity.id,
                    profile_version=versions[owner_a], opportunity_version=stale_opportunity.payload_hash,
                    algorithm_version=ALGORITHM_VERSION, status="failed", attempts=2,
                    available_at=now - timedelta(seconds=1), created_at=now, updated_at=now,
                ),
                PublicOpportunityEvaluationJob(
                    owner_user_id=owner_a, job_id=private_jobs[0].id,
                    profile_version=versions[owner_a], opportunity_version=private_versions[private_jobs[0].id],
                    algorithm_version=ALGORITHM_VERSION, status="completed", attempts=1,
                    available_at=now, created_at=now, updated_at=now,
                ),
                PublicOpportunityEvaluationJob(
                    owner_user_id=owner_b, job_id=private_jobs[1].id,
                    profile_version=versions[owner_b], opportunity_version="stale-private-opportunity-version",
                    algorithm_version=ALGORITHM_VERSION, status="queued", attempts=1,
                    available_at=now, created_at=now, updated_at=now,
                ),
            ])
            db.commit()
            db.expire_all()
            persisted_private_versions = {
                job.id: private_opportunity_version(job)
                for job in db.scalars(select(Job).where(Job.id.in_(private_versions)))
            }
            assert persisted_private_versions == private_versions
            original_title = current_opportunity.title
            public_id = current_opportunity.id

        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                report = audit_connection(connection, now=now)
            finally:
                transaction.rollback()

        assert report["revision"] == "20261228_45"
        assert report["transaction_read_only"] is True
        assert report["users_with_evaluable_profiles"] == 2
        assert report["public_opportunities"] == 3
        assert report["evaluations"] == {
            "total": 5,
            "current": 2,
            "public_current": 1,
            "private_current": 1,
            "expired_by_valid_until": 1,
            "version_stale": 2,
            "private_version_stale": 1,
            "version_discrepancies": {"algorithm": 1, "multiple": 1, "opportunity": 2, "profile": 1},
        }
        assert report["jobs"]["total"] == 6
        assert report["jobs"]["public_targets"] == 4
        assert report["jobs"]["private_targets"] == 2
        assert report["jobs"]["private_version_stale"] == 1
        assert report["jobs"]["queued"] == 2
        assert report["jobs"]["processing"] == 1
        assert report["jobs"]["completed"] == 2
        assert report["jobs"]["failed"] == 1
        assert report["jobs"]["expired_leases"] == 1
        assert report["jobs"]["retry_ready"] == 1
        assert report["jobs"]["version_discrepancies"] == {
            "algorithm": 1, "multiple": 1, "opportunity": 2, "profile": 1,
        }
        assert report["initial_evaluations_remaining_estimate"] == 5
        assert report["anonymous_progress_distribution"] == {
            "0%": 1, "1-24%": 0, "25-49%": 1, "50-74%": 0, "75-99%": 0, "100%": 0,
        }
        serialized = json.dumps(report, sort_keys=True)
        assert "PRIVATE_FIXTURE" not in serialized
        assert owner_a not in serialized and owner_b not in serialized

        cli_report = audit_database(engine.url.render_as_string(hide_password=False))
        assert cli_report["transaction_read_only"] is True
        assert cli_report["public_opportunities"] == 3

        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                with pytest.raises(DBAPIError):
                    connection.execute(
                        update(PublicOpportunity)
                        .where(PublicOpportunity.id == public_id)
                        .values(title="must-not-write")
                    )
            finally:
                transaction.rollback()
        with Session(engine) as db:
            assert db.scalar(select(PublicOpportunity.title).where(PublicOpportunity.id == public_id)) == original_title
    finally:
        engine.dispose()
        cleanup_engine = create_engine(DATABASE_URL, pool_pre_ping=True)
        with cleanup_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)'))
        cleanup_engine.dispose()
