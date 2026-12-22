from datetime import date, datetime
import importlib.util
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.db.session import Base
from app.models import Application, CompanySource, Job, PublicOpportunity, ResumeProfile, UserProfile
from app.services.public_opportunity_catalog import (
    PUBLIC_FIELDS,
    export_public_opportunities,
    import_public_opportunities,
    public_payload,
    validate_public_catalog_schema,
)
from app.services.automation_identity import ensure_automation_identity
from app.core.config import settings


@pytest.fixture
def engine():
    result = create_engine("sqlite://")
    Base.metadata.create_all(result)
    yield result
    result.dispose()


def test_export_is_allowlisted_and_never_serializes_private_relationships(engine):
    with Session(engine) as db:
        profile = ResumeProfile(user_id="candidate-1", full_name="Private Candidate", skills_json=["SECRET-SKILL"])
        db.add(profile)
        db.flush()
        job = Job(
            owner_user_id="candidate-1", source_name="Public Feed", source_url="https://jobs.example/1",
        )
        # Only public attributes are read even when the ORM entity has private relations.
        job.company = "Example Corp"
        job.title = "Software Intern"
        job.description = "Build public systems."
        job.location = "Toronto, Canada"
        job.country = "Canada"
        job.opportunity_type = "job"
        job.apply_url = "https://jobs.example/1"
        job.official_status = "open"
        job.external_id = "req-1"
        job.official_posted_at = None
        job.application_deadline = date(2027, 2, 1)
        job.discovered_from_source = "Public Feed"
        job.verified_from_source = "Employer career page"
        job.last_verified_at = None
        job.raw_data = {"private": "Private Candidate", "secret": "SECRET-SKILL"}
        job.raw_data_hash = "a" * 64
        db.add(job)
        db.flush()
        db.add(Application(owner_user_id="candidate-1", job_id=job.id, status="Saved", notes="PRIVATE-NOTE"))
        db.commit()

        payload = export_public_opportunities(db)
        item = payload["opportunities"][0]
        assert set(item) == PUBLIC_FIELDS
        assert "owner_user_id" not in item and "raw_data" not in item
        serialized = json.dumps(payload)
        assert "Private Candidate" not in serialized
        assert "SECRET-SKILL" not in serialized
        assert "PRIVATE-NOTE" not in serialized


def test_import_is_idempotent_and_does_not_touch_personal_tables(engine):
    payload = {
        "schema_version": 1,
        "count": 1,
        "opportunities": [{
            "source_key": "Example Feed", "external_key": "req-2", "company": "Example Corp",
            "title": "Research Intern", "description": "Public description", "location": "US",
            "country": "United States", "category": "research", "official_url": "https://example.org/jobs/2",
            "posted_date": None, "deadline": None, "status": "unknown", "evidence_source": "Employer",
            "evidence_url": "https://example.org/jobs/2", "evidence_checked_at": None,
            "payload_hash": "",
        }],
    }
    from app.services.public_opportunity_catalog import public_payload_hash
    payload["opportunities"][0]["payload_hash"] = public_payload_hash(payload["opportunities"][0])
    with Session(engine) as db:
        schema = validate_public_catalog_schema(engine)
        assert schema["foreign_keys"] == 0
        first = import_public_opportunities(db, payload)
        second = import_public_opportunities(db, payload)
        assert first["total"] == second["total"] == 1
        assert second["unchanged"] == 1
        assert db.scalar(select(PublicOpportunity).where(PublicOpportunity.external_key == "req-2"))
        assert db.scalar(select(ResumeProfile)) is None
        assert db.scalar(select(UserProfile)) is None
        assert db.scalar(select(Application)) is None


def test_import_rolls_back_the_entire_batch_when_one_record_is_invalid(engine):
    from app.services.public_opportunity_catalog import public_payload_hash

    good = {
        "source_key": "Feed", "external_key": "ok", "company": "Example",
        "title": "Intern", "description": "Public", "location": "", "country": "",
        "category": "job", "official_url": "https://example.org/ok", "posted_date": None,
        "deadline": None, "status": "unknown", "evidence_source": "Feed",
        "evidence_url": "https://example.org/ok", "evidence_checked_at": None, "payload_hash": "",
    }
    good["payload_hash"] = public_payload_hash(good)
    invalid = {**good, "external_key": "bad", "official_url": "http://example.org/bad"}
    invalid["payload_hash"] = public_payload_hash(invalid)
    payload = {"schema_version": 1, "count": 2, "opportunities": [good, invalid]}
    with Session(engine) as db:
        with pytest.raises(ValueError, match="URL or privacy"):
            import_public_opportunities(db, payload)
        db.rollback()
        assert db.scalar(select(__import__("sqlalchemy").func.count()).select_from(PublicOpportunity)) == 0


def test_export_rejects_profile_markers_in_public_text(engine):
    with Session(engine) as db:
        job = Job(owner_user_id="candidate-1", source_name="Feed", source_url="https://example.org/1")
        job.company, job.title = "Example", "Intern"
        job.description = "Contact Santiago Benavent for my resume."
        job.apply_url = "https://example.org/1"
        job.raw_data = {}
        job.raw_data_hash = "b" * 64
        db.add(job)
        db.commit()
        with pytest.raises(ValueError, match="Private-data marker"):
            public_payload(job)


def test_export_redacts_contacts_and_deduplicates_public_identity(engine):
    with Session(engine) as db:
        for owner, contact in (("candidate-a", "jobs@example.org"), ("candidate-b", "+1 (555) 321-4567")):
            job = Job(
                owner_user_id=owner,
                source_name="Feed",
                source_url="https://example.org/req-9",
                external_id="req-9",
                company="Example",
                title="Intern",
                description=f"Public role. Contact {contact}",
                apply_url="https://example.org/req-9",
                raw_data={},
                raw_data_hash="c" * 64,
            )
            db.add(job)
        db.commit()
        payload = export_public_opportunities(db)
        assert payload["count"] == 1
        assert payload["deduplicated_count"] == 1
        serialized = json.dumps(payload)
        assert "jobs@example.org" not in serialized
        assert "555" not in serialized
        assert serialized.count("[contact removed]") >= 1


def test_export_normalizes_public_evidence_timestamp_to_utc(engine):
    with Session(engine) as db:
        job = Job(
            owner_user_id="candidate-a",
            source_name="Official board",
            source_url="https://example.org/verified",
            external_id="verified-1",
            company="Example",
            title="Intern",
            description="Public listing",
            apply_url="https://example.org/verified",
            official_status="open",
            verified_from_source="Official board",
            last_verified_at=datetime(2026, 12, 22, 12, 30),
            raw_data={},
            raw_data_hash="f" * 64,
        )
        db.add(job)
        db.commit()
        item = export_public_opportunities(db)["opportunities"][0]
        assert item["status"] == "open"
        assert item["evidence_checked_at"] == "2026-12-22T12:30:00+00:00"


def test_automation_export_reads_only_its_own_job_rows(engine):
    with Session(engine) as db:
        for owner, key in (("automation-service", "service-job"), ("personal-user", "personal-job")):
            db.add(Job(
                owner_user_id=owner,
                external_id=key,
                source_name="Official Board",
                source_url=f"https://example.org/{key}",
                company="Example",
                title=key,
                description="Public description",
                apply_url=f"https://example.org/{key}",
                raw_data={},
                raw_data_hash="e" * 64,
            ))
        db.commit()
        payload = export_public_opportunities(db, owner_user_id="automation-service")
        assert payload["count"] == 1
        assert payload["opportunities"][0]["external_key"] == "service-job"


def test_public_catalog_alembic_revision_creates_expected_isolated_table():
    migration_path = Path(__file__).parents[1] / "alembic" / "versions" / "20261222_41_public_opportunities.py"
    spec = importlib.util.spec_from_file_location("public_opportunities_revision", migration_path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    migration_engine = create_engine("sqlite://")
    with migration_engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
    schema = validate_public_catalog_schema(migration_engine)
    assert schema == {"table": "public_opportunities", "columns": 18, "identity_unique": True, "foreign_keys": 0}
    migration_engine.dispose()


def test_automation_identity_bootstrap_is_neutral_scoped_and_idempotent(engine, monkeypatch):
    monkeypatch.setattr(settings, "automation_user_id", "automation-service")
    monkeypatch.setattr(settings, "primary_user_id", "personal-owner")
    with Session(engine) as db:
        first = ensure_automation_identity(db)
        second = ensure_automation_identity(db)
        assert first["profile_created"] == 1
        assert second["profile_created"] == 0
        profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == "automation-service"))
        assert profile is not None
        assert profile.full_name == "Internship Radar Automation"
        assert profile.notification_email == ""
        assert profile.skills == [] and profile.projects == []
        sources = list(db.scalars(select(CompanySource)))
        assert sources
        assert all(source.owner_user_id == "automation-service" for source in sources)
        assert all(not source.notes for source in sources)
