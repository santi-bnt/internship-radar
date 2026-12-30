from datetime import date, datetime, timedelta, timezone
import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import CheckConstraint, Column, DateTime, Float, ForeignKey, Integer, MetaData, String, Table, UniqueConstraint, create_engine, event, func, inspect, select, text
from sqlalchemy.orm import Session
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.db.session import Base
from app.models import (
    Application, CompanySource, Job, PublicOpportunity, PublicOpportunityEvaluation,
    PublicOpportunityEvaluationJob, PublicOpportunityRevalidationJob,
    PublicOpportunityTracking, ResumeProfile, UserProfile,
)
from app.schemas.opportunities import OpportunityInput
from app.services import shared_opportunities
from app.services import opportunity_dashboard as dashboard
from app.services.public_opportunity_evaluations import (
    ALGORITHM_VERSION,
    enqueue_all_owners,
    enqueue_owner_evaluations,
    private_opportunity_version,
    next_valid_until,
    profile_version,
    process_evaluation_batch,
    profile_ready_for_evaluation,
)
from app.services.public_opportunity_catalog import (
    PUBLIC_FIELDS,
    export_public_opportunities,
    import_public_opportunities,
    public_payload,
    validate_public_catalog_schema,
)
from app.services import public_opportunity_revalidation as revalidation
from app.services.automation_identity import ensure_automation_identity
from app.core.config import settings
from app.core.service_identity import AUTOMATION_SERVICE_USER_ID


@pytest.fixture
def engine():
    result = create_engine("sqlite://")
    Base.metadata.create_all(result)
    yield result
    result.dispose()


def _ready_profile(owner: str, *, skills: list[str] | None = None) -> UserProfile:
    return UserProfile(
        owner_user_id=owner, full_name="Synthetic Candidate", degree="Engineering",
        university="Synthetic University", graduation_year=2028, gpa=3.5,
        nationality="Mexico", skills=skills or ["Python"],
    )


def test_profile_readiness_rejects_placeholder_education_and_empty_json_evidence():
    incomplete = UserProfile(
        owner_user_id="profile-placeholder", full_name="Synthetic", degree="Unknown",
        university="Not applicable", graduation_year=2028, gpa=0,
        nationality="Synthetic", skills=["Unknown"], projects="[]",
    )
    resume = ResumeProfile(
        user_id="profile-placeholder", skills_json="[]", projects_json="[]",
        experience_json="[]", coursework_json="[]", certifications_json="[]",
    )
    assert not profile_ready_for_evaluation(incomplete, resume)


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


def test_discovery_export_deduplicates_sources_and_enforces_approved_geography(engine):
    with Session(engine) as db:
        db.add_all([
            Job(
                owner_user_id="automation", source_name="ATS A", source_url="https://jobs.example/",
                company="Example", title="Systems Intern", location="Austin, TX",
                country="United States", opportunity_type="job", description="Public listing",
                apply_url="https://jobs.example/req-1?utm_source=ats-a", official_apply_url="https://jobs.example/req-1?utm_source=ats-a",
                external_id="req-1", raw_data_hash="a" * 64,
            ),
            Job(
                owner_user_id="automation", source_name="Community B", source_url="https://community.example/",
                company="Example", title="Systems Intern", location="Austin, TX", country="USA",
                opportunity_type="job", description="Same public listing",
                apply_url="https://JOBS.example/req-1/", official_apply_url="https://JOBS.example/req-1/",
                external_id="different-source-id", raw_data_hash="b" * 64,
            ),
            Job(
                owner_user_id="automation", source_name="Mexico ATS", source_url="https://mexico.example/",
                company="Example Mexico", title="Firmware Intern", location="Guadalajara, Jalisco, Mexico",
                country="Mexico", opportunity_type="job", description="Mexico industry listing",
                apply_url="https://mexico.example/req-2", official_apply_url="https://mexico.example/req-2",
                external_id="req-mx", raw_data_hash="e" * 64,
            ),
            Job(
                owner_user_id="automation", source_name="Canada ATS", source_url="https://canada.example/",
                company="Example Canada", title="Systems Intern", location="Toronto, Canada",
                country="Canada", opportunity_type="industry", description="Canada industry listing",
                apply_url="https://canada.example/req-3", official_apply_url="https://canada.example/req-3",
                external_id="req-ca", raw_data_hash="f" * 64,
            ),
            Job(
                owner_user_id="automation", source_name="US University", source_url="https://university.example/",
                company="Example University", title="Research Intern", location="Boston, MA, United States",
                country="United States", opportunity_type="research", description="US research listing",
                apply_url="https://university.example/research-1", official_apply_url="https://university.example/research-1",
                external_id="research-us", raw_data_hash="1" * 64,
            ),
            Job(
                owner_user_id="automation", source_name="Canada University", source_url="https://canada-university.example/",
                company="Example University Canada", title="Research Intern", location="Toronto, Canada",
                country="Canada", opportunity_type="research", description="Canada research listing",
                apply_url="https://canada-university.example/research-1", official_apply_url="https://canada-university.example/research-1",
                external_id="research-ca", raw_data_hash="2" * 64,
            ),
            Job(
                owner_user_id="automation", source_name="Research Feed", source_url="https://allenai.org/careers",
                company="Allen Institute for AI", title="Ai2 AI for Science Research Internship",
                location="Seattle, WA, United States", country="United States", opportunity_type="research",
                description="Public AI for Science posting", apply_url="https://allenai.org/careers",
                official_apply_url="https://allenai.org/careers", external_id="ai-science",
                raw_data_hash="3" * 64,
            ),
            Job(
                owner_user_id="automation", source_name="Research Feed", source_url="https://allenai.org/careers",
                company="Allen Institute for AI", title="Ai2 Open Ecosystem Research Internship",
                location="Seattle, WA, United States", country="United States", opportunity_type="research",
                description="Public open ecosystem posting", apply_url="https://allenai.org/careers",
                official_apply_url="https://allenai.org/careers", external_id="open-ecosystem",
                raw_data_hash="4" * 64,
            ),
            Job(
                owner_user_id="automation", source_name="Research MX", source_url="https://research.example/",
                company="Example University", title="Research Intern", location="Guadalajara, Mexico",
                country="Mexico", opportunity_type="research", description="Out of approved research scope",
                apply_url="https://research.example/mx", official_apply_url="https://research.example/mx",
                external_id="research-mx", raw_data_hash="c" * 64,
            ),
            Job(
                owner_user_id="automation", source_name="Unknown Board", source_url="https://unknown.example/",
                company="Example", title="Intern", location="Remote", country="Unknown",
                opportunity_type="job", description="Country not established",
                apply_url="https://unknown.example/unknown", official_apply_url="https://unknown.example/unknown",
                external_id="unknown-location", raw_data_hash="d" * 64,
            ),
        ])
        db.commit()
        payload = export_public_opportunities(db, owner_user_id="automation", enforce_automation_scope=True)
    assert payload["count"] == 7
    assert payload["deduplicated_count"] == 1
    assert payload["excluded_reasons"]["unsupported_category_or_geography"] == 2
    categories_by_country = {(row["category"], row["country"]) for row in payload["opportunities"]}
    assert {("job", "United States"), ("job", "Mexico"), ("industry", "Canada"), ("research", "United States"), ("research", "Canada")} <= categories_by_country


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


def test_catalog_import_reuses_existing_identity_for_normalized_cross_source_url(engine):
    from app.services.public_opportunity_catalog import public_payload_hash

    first = {
        "source_key": "Official ATS", "external_key": "ats-123", "company": "Example",
        "title": "Firmware Intern", "description": "Public listing", "location": "Austin, TX",
        "country": "United States", "category": "job", "official_url": "https://jobs.example/req/123",
        "posted_date": None, "deadline": None, "status": "unknown", "evidence_source": "",
        "evidence_url": "https://jobs.example/req/123", "evidence_checked_at": None, "payload_hash": "",
    }
    first["payload_hash"] = public_payload_hash(first)
    second = dict(first, source_key="Community Feed", external_key="community-123",
                  official_url="https://JOBS.example/req/123/?utm_source=community",
                  evidence_url="https://JOBS.example/req/123/?utm_source=community")
    second["payload_hash"] = public_payload_hash(second)
    with Session(engine) as db:
        import_public_opportunities(db, {"schema_version": 1, "count": 1, "opportunities": [first]})
        row = db.scalar(select(PublicOpportunity).where(PublicOpportunity.source_key == "Official ATS"))
        assert row is not None
        original_id = row.id

        merged = import_public_opportunities(
            db,
            {"schema_version": 1, "count": 1, "opportunities": [second]},
            deduplicate_cross_source=True,
        )
        rows = list(db.scalars(select(PublicOpportunity).where(PublicOpportunity.official_url.ilike("%jobs.example/req/123%"))))
        assert merged["cross_source_deduplicated"] == 1
        assert len(rows) == 1 and rows[0].id == original_id
        assert (rows[0].source_key, rows[0].external_key) == ("Official ATS", "ats-123")

        repeated = import_public_opportunities(
            db,
            {"schema_version": 1, "count": 1, "opportunities": [second]},
            deduplicate_cross_source=True,
        )
        assert repeated["total"] == 1


def test_stale_catalog_sync_cannot_replace_newer_public_verification(engine):
    from app.services.public_opportunity_catalog import public_payload_hash

    stale = {
        "source_key": "Official Feed", "external_key": "freshness-1", "company": "Example",
        "title": "Intern", "description": "Old catalog description", "location": "Mexico",
        "country": "Mexico", "category": "job", "official_url": "https://example.org/freshness-1",
        "posted_date": None, "deadline": None, "status": "unknown", "evidence_source": "Feed",
        "evidence_url": "https://example.org/freshness-1", "evidence_checked_at": "2026-12-20T00:00:00+00:00",
        "payload_hash": "",
    }
    stale["payload_hash"] = public_payload_hash(stale)
    stale_payload = {"schema_version": 1, "count": 1, "opportunities": [stale]}
    with Session(engine) as db:
        import_public_opportunities(db, stale_payload)
        current = db.scalar(select(PublicOpportunity).where(PublicOpportunity.external_key == "freshness-1"))
        current.title = "Current verified title"
        current.description = "Current verified description"
        current.status = "open"
        current.evidence_source = "Official employer page"
        current.evidence_url = "https://example.org/current"
        current.evidence_checked_at = datetime.fromisoformat("2026-12-23T12:00:00+00:00")
        current.payload_hash = "f" * 64
        db.commit()

        result = import_public_opportunities(db, stale_payload)
        db.refresh(current)
        assert result["unchanged"] == 1
        assert current.title == "Current verified title"
        assert current.status == "open"
        assert current.evidence_checked_at.replace(tzinfo=timezone.utc) == datetime.fromisoformat("2026-12-23T12:00:00+00:00")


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


def test_shared_catalog_is_projected_into_existing_opportunities_with_owner_isolation(engine):
    with Session(engine) as db:
        row = PublicOpportunity(
            source_key="Official Careers", external_key="guadalajara-1", company="Example",
            title="Embedded Intern", description="Public C++ firmware and embedded systems internship",
            location="Guadalajara, Jalisco, Mexico", country="Mexico", category="job",
            official_url="https://example.org/jobs/guadalajara-1", posted_date=None, deadline=None,
            status="open", evidence_source="Official board", evidence_url="https://example.org/jobs",
            evidence_checked_at=None, payload_hash="a" * 64,
        )
        db.add(row)
        db.add(UserProfile(
            owner_user_id="candidate-a", full_name="Candidate A", degree="Engineering",
            university="Example", graduation_year=2028, nationality="Mexican", gpa=3.7,
            skills=["C++", "Embedded Systems"], work_authorized_countries=["Mexico"],
        ))
        db.add(UserProfile(
            owner_user_id="candidate-b", full_name="Candidate B", degree="Engineering",
            university="Example", graduation_year=2028, nationality="Other", gpa=3.0,
            skills=["Research"], work_authorized_countries=[],
        ))
        db.commit()
        first = shared_opportunities.set_favorite(db, "candidate-a", row, True)
        assessment = OpportunityInput.model_construct(
            program=row.title, organization=row.company, country="Mexico", city="Guadalajara",
            official_url=row.official_url, application_url=row.official_url, description=row.description,
            research_areas=[], lab="", professor="", notes="private note A",
            program_type="Industry Internship", employment_type="Internship", compatibility_level="Strong",
            compatibility_notes="My assessment", international_eligibility="Unknown",
            eligibility_notes="", funding=["Unknown"], funding_notes="", recommendation_letters="Unknown",
            recommendation_notes="", status="Open", priority="High", favorite=True,
            undergraduate_eligible="Unknown", citizenship_restriction="Unknown", host_required="Unknown",
            required_documents=[], deadline=None, deadline_at=None, deadline_notes="", supporting_urls=[],
        )
        second = shared_opportunities.update_assessment(db, "candidate-a", row, assessment)
        assert second["profile_evaluation"]["calculation_status"] == "pending"
        enqueue_owner_evaluations(db, "candidate-a")
        enqueue_owner_evaluations(db, "candidate-b")
        shared_opportunities.list_for_owner(db, "candidate-b", [])
        db.commit()
        result = process_evaluation_batch(db, batch_size=10)
        assert result["completed"] == 2
        other_owner = shared_opportunities.list_for_owner(db, "candidate-b", [])[0]
        first_owner = shared_opportunities.list_for_owner(db, "candidate-a", [])[0]
        assert first["id"] == -row.id
        assert second["country"] == "Mexico" and second["city"] == "Guadalajara"
        assert first_owner["fit_score"] is not None and other_owner["fit_score"] is not None
        assert first_owner["fit_score"] > other_owner["fit_score"]
        assert first_owner["profile_evaluation"]["eligibility_status"] == "ELIGIBLE"
        assert other_owner["profile_evaluation"]["eligibility_status"] != "ELIGIBLE"
        assert first_owner["favorite"] is True and first_owner["notes"] == "private note A"
        assert other_owner["favorite"] is False and other_owner["notes"] == ""
        assert other_owner["fit_score"] != first_owner["fit_score"]
        assert db.scalar(select(func.count()).select_from(PublicOpportunityTracking)) == 1
        assert row.title == "Embedded Intern" and row.country == "Mexico"


def test_shared_application_materializes_only_one_candidate_job(engine):
    with Session(engine) as db:
        row = PublicOpportunity(
            source_key="Official Careers", external_key="application-1", company="Example",
            title="Research Intern", description="Public description", location="Guadalajara, Jalisco, Mexico",
            country="Mexico", category="research", official_url="https://example.org/research/application-1",
            posted_date=None, deadline=None, status="unknown", evidence_source="", evidence_url="https://example.org/research",
            evidence_checked_at=None, payload_hash="b" * 64,
        )
        db.add(row)
        db.commit()
        result = shared_opportunities.apply(db, "candidate-a", row)
        first_job_id = result["materialized_job_id"]
        again = shared_opportunities.apply(db, "candidate-a", row)
        applications = list(db.scalars(select(Application).where(Application.owner_user_id == "candidate-a")))
        jobs = list(db.scalars(select(Job).where(Job.owner_user_id == "candidate-a")))
        assert first_job_id == again["materialized_job_id"]
        assert len(jobs) == 1 and jobs[0].id == first_job_id
        assert len(applications) == 1 and applications[0].status == "Applied"
        assert db.scalar(select(func.count()).select_from(Job).where(Job.owner_user_id == "candidate-b")) == 0
        assert db.scalar(select(func.count()).select_from(Application).where(Application.owner_user_id == "candidate-b")) == 0
        assert db.scalar(select(func.count()).select_from(ResumeProfile)) == 0
        assert result["status"] == "Applied"


def test_reviewed_catalog_has_mexico_and_guadalajara_opportunities():
    catalog = json.loads((Path(__file__).parents[1] / "public_opportunities.json").read_text(encoding="utf-8"))
    rows = catalog["opportunities"]
    mexican = [row for row in rows if row["country"] == "Mexico"]
    guadalajara = [row for row in rows if "guadalajara" in row["location"].casefold() or "jalisco" in row["location"].casefold()]
    assert catalog["count"] == 1412
    assert len(mexican) == 44
    assert len(guadalajara) == 26
    assert all(row["country"] == "Mexico" for row in guadalajara)
    cities = {shared_opportunities._city(row["location"], row["country"]) for row in guadalajara}
    assert "Guadalajara" in cities and "Tlaquepaque" in cities and "Jalisco" in cities
    assert shared_opportunities._city("Tlaquepaque, Jalisco, Mexico", "Mexico") != "Guadalajara"


def test_existing_opportunities_projection_filters_all_44_mexico_catalog_rows(engine):
    catalog = json.loads((Path(__file__).parents[1] / "public_opportunities.json").read_text(encoding="utf-8"))
    with Session(engine) as db:
        result = import_public_opportunities(db, catalog)
        projected = shared_opportunities.list_for_owner(db, "catalog-test-user", [])
        mexican = [row for row in projected if row["country"] == "Mexico"]
        guadalajara_search = [row for row in projected if "guadalajara" in " ".join([row["city"], row["location"], row["program"], row["organization"]]).casefold()]
        assert result["total"] == 1412
        assert len(mexican) == 44
        assert len(guadalajara_search) == 22
        assert any(row["city"] == "Tlaquepaque" and "guadalajara" not in row["location"].casefold() for row in mexican)
        mexico_page = shared_opportunities.page_for_owner(db, "catalog-test-user", query="", filters={"country": "Mexico"}, page=1, page_size=10)
        guadalajara_page = shared_opportunities.page_for_owner(db, "catalog-test-user", query="Guadalajara", filters={"country": "Mexico"}, page=1, page_size=24)
        us_page = shared_opportunities.page_for_owner(db, "catalog-test-user", query="", filters={"country": "United States"}, page=1, page_size=10)
        canada_page = shared_opportunities.page_for_owner(db, "catalog-test-user", query="", filters={"country": "Canada"}, page=1, page_size=10)
        assert mexico_page["total"] == 44 and len(mexico_page["items"]) == 10
        assert guadalajara_page["total"] == 22
        assert us_page["total"] == 356 and len(us_page["items"]) == 10
        assert canada_page["total"] == 291 and len(canada_page["items"]) == 10


def test_unified_dashboard_uses_sql_aggregates_and_durable_queue_without_scoring(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = datetime.now(timezone.utc)
    countries = ["Mexico"] * 44 + ["United States"] * 356 + ["Canada"] * 291 + ["Remote"] * 83 + ["Unknown"] * 637 + ["Switzerland"]
    with Session(engine) as db:
        db.add_all(PublicOpportunity(
            source_key="Performance fixture", external_key=f"catalog-{index}",
            company=f"Company {index % 40}", title=f"Opportunity {index}",
            description="Public description", location="Guadalajara, Jalisco, Mexico" if index < 22 else "Monterrey, Mexico" if index < 44 else country,
            country=country, category="research" if index % 4 == 0 else "job",
            official_url=f"https://example.org/opportunities/{index}", status="open" if index < 200 else "unknown",
            evidence_source="Official careers page" if index < 200 else "",
            evidence_url=f"https://example.org/opportunities/{index}",
            evidence_checked_at=now if index < 200 else None, payload_hash=f"{index:064x}",
        ) for index, country in enumerate(countries))
        db.commit()

    calls = 0
    monkeypatch.setattr(shared_opportunities, "_profile_evaluation", lambda *_args: (_ for _ in ()).throw(AssertionError("request path must not score")))
    with Session(engine) as db:
        first = shared_opportunities.summary_for_owner(db, "performance-user")
        db.commit()
        second = shared_opportunities.summary_for_owner(db, "performance-user")
        assert db.scalar(select(func.count(PublicOpportunityEvaluationJob.id))) == 0
        assert db.scalar(select(func.count(PublicOpportunityEvaluation.id))) == 0
    engine.dispose()

    assert first["total_unique"] == 1412
    assert first["by_country"]["Mexico"] == 44
    assert first["by_country"]["United States"] == 356
    assert first["by_country"]["Canada"] == 291
    assert first["guadalajara_zmg"] == 22
    assert first["public_verified_open"] == 200
    assert first["public_unknown_status_or_evidence"] == 1212
    assert first["by_category"]["Research"] + first["by_category"]["Industry"] == 1412
    assert second["total_unique"] == first["total_unique"]
    assert first["recommendations_status"] == second["recommendations_status"] == "calculating"
    assert first["evaluation_queue"] == {
        "ready": 0, "pending": 1412, "queued": 0, "processing": 0, "failed": 0,
    }


def test_persistent_worker_replaces_the_invalid_private_job_url_query(engine, monkeypatch):
    owner = "worker-regression"
    row = PublicOpportunity(
        source_key="worker-test", external_key="1", company="Example", title="Intern",
        description="Public role", location="Mexico", country="Mexico", category="job",
        official_url="https://example.org/worker", status="unknown", evidence_source="",
        evidence_url="https://example.org/worker", payload_hash="a" * 64,
    )
    monkeypatch.setattr(shared_opportunities, "_profile_evaluation", lambda *_args: {
        "score": 61, "eligibility_status": "UNKNOWN", "recommendation": "Review",
        "reasons": [], "matched_skills": [], "missing_required_skills": [],
    })
    with Session(engine) as db:
        db.add_all([row, _ready_profile(owner)])
        db.commit()
        enqueue_owner_evaluations(db, owner)
        db.commit()
        assert process_evaluation_batch(db, batch_size=1)["completed"] == 1
        evaluation = db.scalar(select(PublicOpportunityEvaluation).where(PublicOpportunityEvaluation.owner_user_id == owner))
        assert evaluation.score == 61
        assert evaluation.public_opportunity_id == row.id
    assert not hasattr(Job, "official_url")


@pytest.mark.parametrize("size", [1412, 5000, 10000])
def test_large_catalog_queues_without_request_scoring_or_ram_cache(size, engine, monkeypatch):
    owner = f"persistent-regression-{size}"
    monkeypatch.setattr(shared_opportunities, "_profile_evaluation", lambda *_args: (_ for _ in ()).throw(AssertionError("HTTP projection scored synchronously")))
    with Session(engine) as db:
        db.add(_ready_profile(owner))
        db.add_all(PublicOpportunity(
            source_key="Synthetic persistent regression", external_key=f"{size}-{index}",
            company=f"Company {index % 50}", title=f"Opportunity {index}",
            description="Public opportunity", location="Mexico", country="Mexico", category="job",
            official_url=f"https://example.org/persistent/{size}/{index}", status="unknown",
            evidence_source="", evidence_url=f"https://example.org/persistent/{size}/{index}",
            payload_hash=f"{index:064x}",
        ) for index in range(size))
        db.commit()
        first = shared_opportunities.page_for_owner(db, owner, filters={"country": "Mexico"}, page_size=24)
        db.commit()
        second = shared_opportunities.page_for_owner(db, owner, filters={"country": "Mexico"}, page_size=24)
        queued = enqueue_owner_evaluations(db, owner, limit=500)
        db.commit()
        assert first["total"] == second["total"] == size
        assert len(first["items"]) == len(second["items"]) == 24
        assert all(item["fit_score"] is None for item in first["items"])
        assert queued["queued"] == min(size, 500)
        assert db.scalar(select(func.count(PublicOpportunityEvaluationJob.id)).where(PublicOpportunityEvaluationJob.owner_user_id == owner)) == min(size, 500)
        assert db.scalar(select(func.count(PublicOpportunityEvaluation.id)).where(PublicOpportunityEvaluation.owner_user_id == owner)) == 0


def test_public_search_predicate_is_ascii_narrowing_with_unicode_and_tracking_fallbacks():
    from sqlalchemy.dialects import postgresql

    db = SimpleNamespace(bind=SimpleNamespace(dialect=postgresql.dialect()))
    predicate = shared_opportunities._public_search_statement(db, "synthetic-owner", "robotics embedded")
    compiled = str(predicate.compile(dialect=postgresql.dialect()))
    assert "ILIKE" in compiled
    assert "octet_length" in compiled
    assert "public_opportunity_tracking" in compiled
    assert "synthetic-owner" in str(predicate.compile(dialect=postgresql.dialect()).params.values())
    assert shared_opportunities._public_search_statement(db, "synthetic-owner", "guadalajara 東京") is None


def test_public_search_does_not_return_unmatched_rows_just_because_owner_tracks_them(engine):
    owner = "search-tracking-owner"
    with Session(engine) as db:
        tracked = PublicOpportunity(
            source_key="search-regression", external_key="tracked",
            company="Synthetic Company", title="Robotics Embedded Internship",
            description="Robotics firmware role", location="Guadalajara, Mexico", country="Mexico",
            category="research", official_url="https://example.org/search/tracked",
            status="unknown", evidence_source="", evidence_url="", payload_hash="a" * 64,
        )
        matched = PublicOpportunity(
            source_key="search-regression", external_key="matched",
            company="Synthetic Company", title="Unique Incremental Firmware Internship",
            description="Embedded systems research role", location="Guadalajara, Mexico", country="Mexico",
            category="research", official_url="https://example.org/search/matched",
            status="unknown", evidence_source="", evidence_url="", payload_hash="b" * 64,
        )
        db.add_all([tracked, matched])
        db.flush()
        db.add(PublicOpportunityTracking(
            owner_user_id=owner,
            public_opportunity_id=tracked.id,
            details={"favorite": True, "notes": "private note that does not match the query"},
        ))
        db.commit()
        matched_id = matched.id

        result = shared_opportunities.page_for_owner(
            db, owner, query="Unique Incremental Firmware Internship", page_size=5,
        )

    assert result["total"] == 1
    assert [item["id"] for item in result["items"]] == [-matched_id]


def test_dashboard_recommendations_match_opportunities_ranking_from_persisted_evaluations(engine):
    owner = "dashboard-ranking-consistency"
    profile = UserProfile(
        owner_user_id=owner,
        full_name="Synthetic Candidate",
        degree="B.S. Engineering",
        university="Synthetic University",
        graduation_year=2028,
        gpa=3.7,
        nationality="Mexico",
        skills=["Python", "Robotics"],
        projects=[{"name": "Robotics project", "details": "Python and robotics"}],
        preferred_roles=["Robotics Intern"],
    )
    with Session(engine) as db:
        db.add(profile)
        db.add_all([
            PublicOpportunity(
                source_key="dashboard-ranking", external_key=f"ranking-{index}",
                company="Synthetic Lab", title=title,
                description=description, location="Austin, United States", country="United States",
                category="job", official_url=f"https://example.org/ranking/{index}",
                status="unknown", evidence_source="", evidence_url=f"https://example.org/evidence/{index}",
                payload_hash=f"{index + 1:064x}",
            )
            for index, (title, description) in enumerate((
                ("Robotics internship", "Python and robotics required"),
                ("Research assistant", "Archival history and music studies"),
            ))
        ])
        db.commit()

    with Session(engine) as db:
        enqueue_owner_evaluations(db, owner)
        db.commit()
        assert process_evaluation_batch(db, batch_size=2)["completed"] == 2
        summary = shared_opportunities.summary_for_owner(db, owner)
        page = shared_opportunities.page_for_owner(db, owner, page_size=24)
        db.commit()
        assert summary["recommendations_status"] == "ready"
        assert [item["id"] for item in summary["best_matches"]] == [item["id"] for item in page["items"]]
        assert [item["fit_score"] for item in summary["best_matches"]] == [item["fit_score"] for item in page["items"]]
        assert summary["evaluation_queue"]["ready"] == 2
        assert summary["total_unique"] == page["total"] == 2


def test_dashboard_scoring_progress_is_scoped_to_the_authenticated_owner(engine):
    owner_a, owner_b = "progress-owner-a", "progress-owner-b"
    profile_a = UserProfile(
        owner_user_id=owner_a, full_name="Candidate A", degree="Engineering", university="Example",
        graduation_year=2028, gpa=3.5, nationality="Mexico", skills=["Python"],
    )
    profile_b = UserProfile(
        owner_user_id=owner_b, full_name="Candidate B", degree="Engineering", university="Example",
        graduation_year=2028, gpa=3.5, nationality="Canada", skills=["Robotics"],
    )
    rows = [PublicOpportunity(
        source_key="owner-progress", external_key=str(index), company="Example", title=f"Role {index}",
        description="Internship", location="Remote", country="United States", category="job",
        official_url=f"https://example.org/progress/{index}", status="unknown", evidence_source="",
        evidence_url="", payload_hash=f"{index + 10:064x}",
    ) for index in range(2)]
    with Session(engine) as db:
        db.add_all([profile_a, profile_b, *rows])
        db.flush()
        db.add(PublicOpportunityEvaluation(
            owner_user_id=owner_a, public_opportunity_id=rows[0].id, profile_version=profile_version(profile_a, None),
            opportunity_version=rows[0].payload_hash, algorithm_version=ALGORITHM_VERSION, score=88,
            eligibility_status="ELIGIBLE", recommendation="Apply Today", result={
                "score": 88, "eligibility_status": "ELIGIBLE", "recommendation": "Apply Today",
                "reasons": [], "matched_skills": ["Python"], "missing_required_skills": [],
            }, evaluated_at=datetime.now(timezone.utc), valid_until=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        db.commit()
        summary_a = shared_opportunities.summary_for_owner(db, owner_a)
        summary_b = shared_opportunities.summary_for_owner(db, owner_b)

    assert summary_a["evaluation_queue"]["ready"] == 1
    assert summary_a["evaluation_queue"]["pending"] == 1
    assert summary_b["evaluation_queue"]["ready"] == 0
    assert summary_b["evaluation_queue"]["pending"] == 2
    assert len(summary_b["best_matches"]) == 2
    assert all(item["fit_score"] is None and item["eligibility_status"] == "UNKNOWN" for item in summary_b["best_matches"])


def test_materialized_public_duplicate_uses_same_current_score_in_dashboard_and_queue(engine):
    owner = "shared-score-owner"
    profile = UserProfile(
        owner_user_id=owner, full_name="Synthetic Candidate", degree="Engineering",
        university="Synthetic University", graduation_year=2028, gpa=3.7,
        nationality="Mexico", skills=["Python"],
    )
    public = PublicOpportunity(
        source_key="shared-score", external_key="1", company="Example", title="Robotics intern",
        description="Python role", location="Guadalajara, Mexico", country="Mexico", category="job",
        official_url="https://example.org/shared-score?utm_source=catalog", status="unknown",
        evidence_source="", evidence_url="", payload_hash="c" * 64,
    )
    with Session(engine) as db:
        db.add_all([profile, public])
        db.flush()
        job, _ = dashboard.save(db, owner, OpportunityInput(
            program="Robotics intern", organization="Example", country="Mexico", city="Guadalajara",
            official_url="https://example.org/shared-score", description="Private saved snapshot",
        ))
        db.add(PublicOpportunityEvaluation(
            owner_user_id=owner, public_opportunity_id=public.id,
            profile_version=profile_version(profile, None), opportunity_version=public.payload_hash,
            algorithm_version=ALGORITHM_VERSION, score=73, eligibility_status="UNKNOWN",
            recommendation="Review", result={
                "score": 73, "eligibility_status": "UNKNOWN", "recommendation": "Review",
                "reasons": ["Persisted current profile evaluation"], "matched_skills": ["Python"],
                "missing_required_skills": [],
            }, evaluated_at=datetime.now(timezone.utc), valid_until=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        db.commit()
        private = dashboard.list_opportunities(db, owner)
        current_job_evaluation = shared_opportunities.current_profile_evaluations_for_jobs(db, owner, [job])[job.id]
        page = shared_opportunities.page_for_owner(db, owner, existing_jobs=private, page_size=10)
        summary = shared_opportunities.summary_for_owner(db, owner, existing_jobs=private)
        db.commit()

    assert page["total"] == 1
    assert len(page["items"]) == 1
    assert page["items"][0]["fit_score"] == 73
    assert page["items"][0]["profile_evaluation"]["recommendation"] == "Review"
    assert current_job_evaluation["evaluation"]["score"] == 73
    assert current_job_evaluation["publication_status"] == "Unknown"
    assert current_job_evaluation["evaluation"]["score"] == page["items"][0]["fit_score"]
    assert [(item["id"], item["fit_score"]) for item in summary["best_matches"]] == [
        (page["items"][0]["id"], 73),
    ]


def test_private_job_evaluation_is_durable_owner_scoped_and_version_current(engine, monkeypatch):
    owner, other_owner = "private-score-owner", "other-private-score-owner"
    now = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
    candidate = Job(
        owner_user_id=owner, source_name="manual", source_url="https://private.example/role",
        opportunity_type="job", status="saved", title="Python Internship", company="Example",
        country="Mexico", location="Remote from Mexico", remote_type="Remote",
        description="Python internship role", requirements="Python required", apply_url="https://private.example/role",
        raw_data_hash="private-score-fixture",
    )
    with Session(engine) as db:
        db.add_all([_ready_profile(owner), _ready_profile(other_owner), candidate])
        db.commit()
        expected_version = private_opportunity_version(candidate)
        queued = enqueue_owner_evaluations(
            db, owner, now=now, limit=1, include_public=False, private_job_ids={candidate.id},
        )
        db.commit()
        queue = db.scalar(select(PublicOpportunityEvaluationJob).where(
            PublicOpportunityEvaluationJob.owner_user_id == owner,
            PublicOpportunityEvaluationJob.job_id == candidate.id,
        ))
        assert queued == {"stale": 1, "queued": 1}
        assert queue is not None and queue.public_opportunity_id is None
        assert queue.opportunity_version == expected_version
        monkeypatch.setattr(shared_opportunities, "_private_job_evaluation", lambda *_args: {
            "score": 82, "eligibility_status": "ELIGIBLE", "recommendation": "Apply Now",
            "reasons": ["Synthetic current private score"], "matched_skills": ["Python"],
            "missing_required_skills": [],
        })
        processed = process_evaluation_batch(db, batch_size=1, now=now)
        assert processed == {"claimed": 1, "completed": 1, "retried": 0, "failed": 0}
        evaluation = db.scalar(select(PublicOpportunityEvaluation).where(
            PublicOpportunityEvaluation.owner_user_id == owner,
            PublicOpportunityEvaluation.job_id == candidate.id,
        ))
        assert evaluation is not None and evaluation.score == 82
        assert evaluation.public_opportunity_id is None
        assert evaluation.opportunity_version == expected_version
        projected = shared_opportunities.current_profile_evaluations_for_jobs(db, owner, [candidate])[candidate.id]
        assert projected["fit_score"] == 82
        assert projected["evaluation"]["calculation_status"] == "ready"
        assert shared_opportunities.current_profile_evaluations_for_jobs(db, other_owner, [candidate]) == {}
        unchanged = enqueue_owner_evaluations(
            db, owner, now=now, limit=1, include_public=False, private_job_ids={candidate.id},
        )
        assert unchanged == {"stale": 0, "queued": 0}
        candidate.description = "Changed source content invalidates the private score"
        db.flush()
        invalidated = shared_opportunities.current_profile_evaluations_for_jobs(db, owner, [candidate])[candidate.id]
        assert invalidated["fit_score"] is None
        assert invalidated["evaluation"]["calculation_status"] == "pending"


def test_scoring_algorithm_version_change_requeues_persisted_results(engine):
    owner = "algorithm-version-owner"
    profile = UserProfile(
        owner_user_id=owner, full_name="Synthetic", degree="Engineering",
        university="Example University", graduation_year=2028, gpa=3.6,
        nationality="Mexico", skills=["Python"],
    )
    row = PublicOpportunity(
        source_key="algorithm-version", external_key="1", company="Example", title="Python intern",
        description="Python role", location="Mexico", country="Mexico", category="job",
        official_url="https://example.org/algorithm-version", status="unknown", evidence_source="",
        evidence_url="", payload_hash="2" * 64,
    )
    with Session(engine) as db:
        db.add_all([profile, row])
        db.flush()
        db.add(PublicOpportunityEvaluation(
            owner_user_id=owner, public_opportunity_id=row.id,
            profile_version=profile_version(profile, None), opportunity_version=row.payload_hash,
            algorithm_version="public-score-v2", score=96, eligibility_status="ELIGIBLE",
            recommendation="Apply Today", result={"score": 96},
            evaluated_at=datetime.now(timezone.utc), valid_until=None,
        ))
        db.commit()
        queued = enqueue_owner_evaluations(db, owner)
        db.commit()
        job = db.scalar(select(PublicOpportunityEvaluationJob).where(
            PublicOpportunityEvaluationJob.owner_user_id == owner,
            PublicOpportunityEvaluationJob.public_opportunity_id == row.id,
        ))

    assert queued["queued"] == 1
    assert job is not None
    assert job.status == "queued"
    assert job.algorithm_version == ALGORITHM_VERSION
    assert job.algorithm_version != "public-score-v2"


def test_stale_open_evidence_is_projected_as_pending_not_verified(engine):
    owner = "stale-evidence-owner"
    old = datetime.now(timezone.utc) - timedelta(days=120)
    with Session(engine) as db:
        db.add(PublicOpportunity(
            source_key="stale-evidence", external_key="1", company="Example", title="Old open role",
            description="Public role", location="Mexico", country="Mexico", category="job",
            official_url="https://example.org/stale-open", status="open",
            evidence_source="Official careers page", evidence_url="https://example.org/stale-open",
            evidence_checked_at=old, payload_hash="d" * 64,
        ))
        db.commit()
        page = shared_opportunities.page_for_owner(db, owner, page_size=10)
        summary = shared_opportunities.summary_for_owner(db, owner)

    assert page["items"][0]["status"] == "Unknown"
    assert summary["public_verified_open"] == 0
    assert summary["public_unknown_status_or_evidence"] == 1


def test_accented_mexico_and_jalisco_locations_share_geographic_normalization(engine):
    with Session(engine) as db:
        db.add_all([
            PublicOpportunity(
                source_key="accent-location", external_key="country", company="Example", title="Guadalajara role",
                description="Role", location="Guadalajara, Jalisco", country="México", category="job",
                official_url="https://example.org/accent/country", status="unknown", evidence_source="",
                evidence_url="", payload_hash="e" * 64,
            ),
            PublicOpportunity(
                source_key="accent-location", external_key="unknown", company="Example", title="Tlaquepaque role",
                description="Role", location="Tlaquepaque, Jalisco", country="Unknown", category="research",
                official_url="https://example.org/accent/unknown", status="unknown", evidence_source="",
                evidence_url="", payload_hash="f" * 64,
            ),
            PublicOpportunity(
                source_key="accent-location", external_key="jalisco-other", company="Example", title="Puerto Vallarta role",
                description="Role", location="Puerto Vallarta, Jalisco", country="Unknown", category="job",
                official_url="https://example.org/accent/puerto-vallarta", status="unknown", evidence_source="",
                evidence_url="", payload_hash="a" * 64,
            ),
        ])
        db.commit()
        mexico = shared_opportunities.page_for_owner(db, "accent-location-owner", filters={"country": "Mexico"}, page_size=10)
        summary = shared_opportunities.summary_for_owner(db, "accent-location-owner")

        zmg = shared_opportunities.page_for_owner(db, "accent-location-owner", filters={"metro_area": "Guadalajara ZMG"}, page_size=10)

    assert mexico["total"] == 2
    assert zmg["total"] == 2
    assert summary["by_country"]["Mexico"] == 2
    assert summary["guadalajara_zmg"] == 2


def test_priority_projection_applies_score_recommendation_remote_and_company_filters(engine):
    owner = "priority-filter-owner"
    profile = UserProfile(
        owner_user_id=owner, full_name="Synthetic", degree="Engineering", university="Example",
        graduation_year=2028, gpa=3.5, nationality="Mexico", skills=["Python"],
    )
    row = PublicOpportunity(
        source_key="priority-filter", external_key="1", company="NVIDIA", title="Remote robotics intern",
        description="Python role", location="Remote from Mexico", country="United States", category="job",
        official_url="https://example.org/priority-filter", status="unknown", evidence_source="",
        evidence_url="", payload_hash="1" * 64,
    )
    high_raw_score = PublicOpportunity(
        source_key="priority-filter", external_key="2", company="Generic Company", title="Raw-score leader",
        description="Unrelated role", location="United States", country="United States", category="job",
        official_url="https://example.org/priority-filter-2", status="unknown", evidence_source="",
        evidence_url="", payload_hash="2" * 64,
    )
    with Session(engine) as db:
        db.add_all([profile, row, high_raw_score])
        db.flush()
        db.add(PublicOpportunityEvaluation(
            owner_user_id=owner, public_opportunity_id=row.id,
            profile_version=profile_version(profile, None), opportunity_version=row.payload_hash,
            algorithm_version=ALGORITHM_VERSION, score=82, eligibility_status="ELIGIBLE",
            recommendation="Apply Today", result={
                "score": 82, "eligibility_status": "ELIGIBLE", "recommendation": "Apply Today",
                "reasons": [], "matched_skills": ["Python"], "missing_required_skills": [],
            }, evaluated_at=datetime.now(timezone.utc), valid_until=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        db.add(PublicOpportunityEvaluation(
            owner_user_id=owner, public_opportunity_id=high_raw_score.id,
            profile_version=profile_version(profile, None), opportunity_version=high_raw_score.payload_hash,
            algorithm_version=ALGORITHM_VERSION, score=100, eligibility_status="NOT_ELIGIBLE",
            recommendation="Not Eligible", result={
                "score": 100, "eligibility_status": "NOT_ELIGIBLE", "recommendation": "Not Eligible",
                "reasons": [], "matched_skills": [], "missing_required_skills": [],
            }, evaluated_at=datetime.now(timezone.utc), valid_until=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        db.commit()
        result = shared_opportunities.page_for_owner(db, owner, filters={
            "min_score": "80", "recommendation": "Apply Today", "remote_type": "Remote",
            "profile_eligibility": "ELIGIBLE", "target_group": "Semiconductors",
        }, page_size=10)
        priority = shared_opportunities.page_for_owner(db, owner, filters={
            "min_score": "80", "recommendation": "Apply Today", "remote_type": "Remote",
            "profile_eligibility": "ELIGIBLE", "target_group": "Semiconductors",
        }, sort="Priority", page_size=5)
        summary = shared_opportunities.summary_for_owner(db, owner)

    assert result["total"] == 1
    assert result["items"][0]["fit_score"] == 82
    assert result["items"][0]["profile_evaluation"]["recommendation"] == "Apply Today"
    assert priority["items"][0]["id"] == result["items"][0]["id"]
    assert priority["items"][0]["fit_score"] == result["items"][0]["fit_score"]
    assert priority["items"][0]["profile_evaluation"]["eligibility_status"] == result["items"][0]["profile_evaluation"]["eligibility_status"]
    summarized = next(item for item in summary["best_matches"] if item["id"] == result["items"][0]["id"])
    assert summarized["fit_score"] == result["items"][0]["fit_score"]
    assert summarized["eligibility_status"] == result["items"][0]["profile_evaluation"]["eligibility_status"]
    assert summarized["status"] == result["items"][0]["status"]
    assert "Eligibility confirmed" in result["items"][0]["priority_reasons"]
    assert "Target company" in result["items"][0]["priority_reasons"]


def test_priority_queue_uses_eligibility_and_reasons_not_score_alone(engine):
    owner = "priority-rank-owner"
    profile = UserProfile(
        owner_user_id=owner, full_name="Synthetic", degree="Engineering", university="Example",
        graduation_year=2028, gpa=3.5, nationality="Mexico", skills=["Python"],
    )
    with Session(engine) as db:
        db.add(profile)
        db.flush()
        opportunities = [
            PublicOpportunity(source_key="priority-rank", external_key="eligible", company="Intel", title="Eligible target",
                description="Role", location="Mexico", country="Mexico", category="job", official_url="https://example.org/eligible",
                status="unknown", evidence_source="", evidence_url="", payload_hash="a" * 64),
            PublicOpportunity(source_key="priority-rank", external_key="blocked", company="Generic", title="Higher score blocked",
                description="Role", location="United States", country="United States", category="job", official_url="https://example.org/blocked",
                status="unknown", evidence_source="", evidence_url="", payload_hash="b" * 64),
        ]
        db.add_all(opportunities)
        db.flush()
        for row, score, eligibility in ((opportunities[0], 82, "ELIGIBLE"), (opportunities[1], 100, "NOT_ELIGIBLE")):
            db.add(PublicOpportunityEvaluation(
                owner_user_id=owner, public_opportunity_id=row.id, profile_version=profile_version(profile, None),
                opportunity_version=row.payload_hash, algorithm_version=ALGORITHM_VERSION, score=score,
                eligibility_status=eligibility, recommendation="Review", result={
                    "score": score, "eligibility_status": eligibility, "recommendation": "Review",
                    "reasons": [], "matched_skills": [], "missing_required_skills": [],
                }, evaluated_at=datetime.now(timezone.utc), valid_until=datetime.now(timezone.utc) + timedelta(days=1),
            ))
        db.commit()
        result = shared_opportunities.page_for_owner(db, owner, sort="Priority", page_size=5)

    assert result["items"][0]["program"] == "Eligible target"
    assert "Eligibility confirmed" in result["items"][0]["priority_reasons"]
    assert all(item["program"] != "Higher score blocked" for item in result["items"])


def test_priority_queue_excludes_confirmed_blockers_and_gates_pending_scores(engine):
    owner = "priority-safety-owner"
    profile = UserProfile(
        owner_user_id=owner, full_name="Synthetic", degree="Engineering", university="Example",
        graduation_year=2028, gpa=3.5, nationality="Mexico", skills=["Python"],
    )
    now = datetime.now(timezone.utc)
    with Session(engine) as db:
        db.add(profile)
        db.flush()
        rows = [
            PublicOpportunity(source_key="priority-safety", external_key="eligible", company="Example", title="Eligible scored",
                description="Role", location="Guadalajara, Mexico", country="Mexico", category="job", official_url="https://example.org/eligible-scored",
                status="open", evidence_source="Official board", evidence_url="https://example.org/eligible-scored", evidence_checked_at=now,
                deadline=date.today() + timedelta(days=8), payload_hash="1" * 64),
            PublicOpportunity(source_key="priority-safety", external_key="unknown", company="Example", title="Unknown eligibility scored",
                description="Role", location="Puerto Vallarta, Mexico", country="Mexico", category="job", official_url="https://example.org/unknown-scored",
                status="unknown", evidence_source="", evidence_url="", payload_hash="2" * 64),
            PublicOpportunity(source_key="priority-safety", external_key="ineligible", company="Example", title="Confirmed incompatible",
                description="Role", location="United States", country="United States", category="job", official_url="https://example.org/ineligible",
                status="open", evidence_source="Official board", evidence_url="https://example.org/ineligible", evidence_checked_at=now,
                payload_hash="3" * 64),
            PublicOpportunity(source_key="priority-safety", external_key="closed", company="Example", title="Closed posting",
                description="Role", location="Canada", country="Canada", category="job", official_url="https://example.org/closed",
                status="closed", evidence_source="Official board", evidence_url="https://example.org/closed", evidence_checked_at=now,
                payload_hash="4" * 64),
            PublicOpportunity(source_key="priority-safety", external_key="expired", company="Example", title="Expired deadline",
                description="Role", location="Canada", country="Canada", category="job", official_url="https://example.org/expired",
                status="open", evidence_source="Official board", evidence_url="https://example.org/expired", evidence_checked_at=now,
                deadline=date.today() - timedelta(days=1), payload_hash="5" * 64),
            PublicOpportunity(source_key="priority-safety", external_key="pending", company="Intel", title="Pending target score",
                description="Role", location="Mexico", country="Mexico", category="job", official_url="https://example.org/pending-target",
                status="unknown", evidence_source="", evidence_url="", payload_hash="6" * 64),
            PublicOpportunity(source_key="priority-safety", external_key="pinned-pending", company="NVIDIA", title="Personally prioritized pending score",
                description="Role", location="Mexico", country="Mexico", category="job", official_url="https://example.org/pinned-pending",
                status="unknown", evidence_source="", evidence_url="", payload_hash="7" * 64),
            PublicOpportunity(source_key="priority-safety", external_key="applied", company="Intel", title="Already applied high score",
                description="Role", location="Mexico", country="Mexico", category="job", official_url="https://example.org/already-applied",
                status="unknown", evidence_source="", evidence_url="", payload_hash="8" * 64),
        ]
        db.add_all(rows)
        db.flush()
        for row, score, eligibility in (
            (rows[0], 82, "ELIGIBLE"),
            (rows[1], 75, "UNKNOWN"),
            (rows[2], 100, "NOT_ELIGIBLE"),
            (rows[3], 99, "ELIGIBLE"),
            (rows[4], 98, "ELIGIBLE"),
        ):
            db.add(PublicOpportunityEvaluation(
                owner_user_id=owner, public_opportunity_id=row.id, profile_version=profile_version(profile, None),
                opportunity_version=row.payload_hash, algorithm_version=ALGORITHM_VERSION, score=score,
                eligibility_status=eligibility, recommendation="Review", result={
                    "score": score, "eligibility_status": eligibility, "recommendation": "Review",
                    "reasons": [], "matched_skills": [], "missing_required_skills": [],
                }, evaluated_at=now, valid_until=now + timedelta(days=1),
            ))
        db.add(PublicOpportunityTracking(
            owner_user_id=owner, public_opportunity_id=rows[6].id, details={"priority": "High"},
        ))
        db.add(PublicOpportunityTracking(
            owner_user_id=owner, public_opportunity_id=rows[7].id, details={"status": "Applied"},
        ))
        db.add(PublicOpportunityEvaluation(
            owner_user_id=owner, public_opportunity_id=rows[7].id, profile_version=profile_version(profile, None),
            opportunity_version=rows[7].payload_hash, algorithm_version=ALGORITHM_VERSION, score=99,
            eligibility_status="ELIGIBLE", recommendation="Apply Today", result={
                "score": 99, "eligibility_status": "ELIGIBLE", "recommendation": "Apply Today",
                "reasons": [], "matched_skills": [], "missing_required_skills": [],
            }, evaluated_at=now, valid_until=now + timedelta(days=1),
        ))
        db.commit()

        priority = shared_opportunities.page_for_owner(db, owner, sort="Priority", page_size=20)
        table = shared_opportunities.page_for_owner(db, owner, sort="Best Match", page_size=20)

    priority_names = [item["program"] for item in priority["items"]]
    assert priority_names[0] == "Eligible scored"
    assert priority_names.index("Eligible scored") < priority_names.index("Unknown eligibility scored")
    assert priority_names.index("Unknown eligibility scored") < priority_names.index("Personally prioritized pending score")
    pinned_pending = priority["items"][priority_names.index("Personally prioritized pending score")]
    assert "Marked high priority by you" in pinned_pending["priority_reasons"]
    assert any("Score pending" in reason for reason in pinned_pending["priority_reasons"])
    assert "Eligibility unknown; review requirements" in priority["items"][priority_names.index("Unknown eligibility scored")]["priority_reasons"]
    assert not {"Confirmed incompatible", "Closed posting", "Expired deadline", "Already applied high score", "Pending target score"}.intersection(priority_names)
    evaluated_scores = [item["fit_score"] for item in priority["items"] if item["fit_score"] is not None]
    assert evaluated_scores == sorted(evaluated_scores, reverse=True)

    table_scores = [item["fit_score"] for item in table["items"]]
    numeric_scores = [score for score in table_scores if score is not None]
    assert numeric_scores == sorted(numeric_scores, reverse=True)
    assert table_scores[-2:] == [None, None]
    assert all(item["profile_evaluation"]["calculation_status"] == "pending" for item in table["items"] if item["fit_score"] is None)
    by_name = {item["program"]: item for item in table["items"]}
    assert by_name["Closed posting"]["current_publication_status"] == "Closed"
    assert by_name["Unknown eligibility scored"]["profile_evaluation"]["eligibility_status"] == "UNKNOWN"


def test_priority_pagination_ranks_all_current_scores_before_returning_a_page(engine):
    owner = "priority-global-ranking-owner"
    profile = UserProfile(
        owner_user_id=owner, full_name="Synthetic", degree="Engineering", university="Example",
        graduation_year=2028, gpa=3.5, nationality="Mexico", skills=["Python"],
    )
    now = datetime.now(timezone.utc)
    with Session(engine) as db:
        db.add(profile)
        db.flush()
        rows = [PublicOpportunity(
            source_key="priority-global-ranking", external_key=str(index), company="Example",
            title=f"Role {index:02}", description="Role", location="Mexico", country="Mexico", category="job",
            official_url=f"https://example.org/priority-global/{index}", status="unknown", evidence_source="",
            evidence_url="", payload_hash=f"{index + 30:064x}",
        ) for index in range(12)]
        db.add_all(rows)
        db.flush()
        for index, row in enumerate(rows):
            score = 100 - index
            db.add(PublicOpportunityEvaluation(
                owner_user_id=owner, public_opportunity_id=row.id, profile_version=profile_version(profile, None),
                opportunity_version=row.payload_hash, algorithm_version=ALGORITHM_VERSION, score=score,
                eligibility_status="ELIGIBLE", recommendation="Apply Today", result={
                    "score": score, "eligibility_status": "ELIGIBLE", "recommendation": "Apply Today",
                    "reasons": [], "matched_skills": ["Python"], "missing_required_skills": [],
                }, evaluated_at=now, valid_until=now + timedelta(days=1),
            ))
        db.commit()
        first = shared_opportunities.page_for_owner(db, owner, sort="Priority", page=1, page_size=3)
        second = shared_opportunities.page_for_owner(db, owner, sort="Priority", page=2, page_size=3)

    assert [item["fit_score"] for item in first["items"]] == [100, 99, 98]
    assert [item["fit_score"] for item in second["items"]] == [97, 96, 95]
    assert first["total"] == second["total"] == 12


def test_private_publication_projection_does_not_relabel_stale_or_unverified_open_as_current():
    now = datetime.now(timezone.utc)
    assert shared_opportunities._private_publication_projection({
        "official_status": "open", "verified_from_source": "Official employer site", "last_verified_at": now,
    }) == ("Open", now)
    status, _checked = shared_opportunities._private_publication_projection({
        "official_status": "open", "verified_from_source": "Official employer site",
        "last_verified_at": now - timedelta(days=45),
    })
    assert status == "Unknown"
    status, _checked = shared_opportunities._private_publication_projection({
        "official_status": "open", "last_verified_at": now,
    })
    assert status == "Unknown"
    assert shared_opportunities._private_publication_projection({"official_status": "closed"})[0] == "Closed"


def test_priority_does_not_treat_unpersisted_private_fit_as_a_current_score():
    item = {
        "program": "Synthetic private posting", "fit_score": 99, "priority": "Medium",
        "status": "Open", "current_publication_status": "Open",
    }
    assert shared_opportunities._private_priority_exclusion(item) == "evaluation_pending"
    manually_pinned = {**item, "priority": "High"}
    assert shared_opportunities._private_priority_exclusion(manually_pinned) is None
    assert shared_opportunities._priority_order_key(item)[0] > shared_opportunities._priority_order_key({
        "program": "Current evaluated posting", "fit_score": 80,
        "profile_evaluation": {"score": 80, "eligibility_status": "ELIGIBLE", "calculation_status": "ready"},
    })[0]


def test_profile_content_changes_invalidate_durable_evaluations(engine, monkeypatch):
    owner = "profile-version-persistent"
    calls = []
    monkeypatch.setattr(shared_opportunities, "_profile_evaluation", lambda _row, profile, _resume: (
        calls.append(tuple(profile.skills or [])) or {
            "score": len(profile.skills or []), "eligibility_status": "UNKNOWN", "recommendation": "Review",
            "reasons": [], "matched_skills": [], "missing_required_skills": [],
        }
    ))
    with Session(engine) as db:
        profile = UserProfile(
            owner_user_id=owner, full_name="Synthetic", degree="Engineering", university="Example",
            graduation_year=2028, gpa=3.5, nationality="Mexico", skills=["Python"],
        )
        row = PublicOpportunity(
            source_key="version", external_key="1", company="Example", title="Intern", description="Python",
            location="Mexico", country="Mexico", category="job", official_url="https://example.org/version",
            status="unknown", evidence_source="", evidence_url="https://example.org/version", payload_hash="b" * 64,
        )
        db.add_all([profile, row])
        db.commit()
        enqueue_owner_evaluations(db, owner)
        db.commit()
        assert process_evaluation_batch(db, batch_size=1)["completed"] == 1
        evaluation = db.scalar(select(PublicOpportunityEvaluation).where(PublicOpportunityEvaluation.owner_user_id == owner))
        assert evaluation.score == 1
        profile.skills = ["Python", "Robotics"]
        db.commit()
        queued = enqueue_owner_evaluations(db, owner)
        assert queued == {"stale": 1, "queued": 1}
        db.commit()
        assert process_evaluation_batch(db, batch_size=1)["completed"] == 1
        refreshed = db.scalar(select(PublicOpportunityEvaluation).where(PublicOpportunityEvaluation.owner_user_id == owner))
        assert refreshed.score == 2
        assert calls == [("Python",), ("Python", "Robotics")]


def test_durable_jobs_coalesce_and_recover_expired_leases(engine, monkeypatch):
    owner = "durable-lease-owner"
    monkeypatch.setattr(shared_opportunities, "_profile_evaluation", lambda *_args: {
        "score": 50, "eligibility_status": "UNKNOWN", "recommendation": "Review",
        "reasons": [], "matched_skills": [], "missing_required_skills": [],
    })
    with Session(engine) as db:
        db.add(_ready_profile(owner))
        row = PublicOpportunity(
            source_key="lease", external_key="1", company="Example", title="Intern", description="Public",
            location="Mexico", country="Mexico", category="job", official_url="https://example.org/lease",
            status="unknown", evidence_source="", evidence_url="https://example.org/lease", payload_hash="c" * 64,
        )
        db.add(row)
        db.commit()
        enqueue_owner_evaluations(db, owner)
        enqueue_owner_evaluations(db, owner)
        db.commit()
        assert db.scalar(select(func.count(PublicOpportunityEvaluationJob.id))) == 1
        job = db.scalar(select(PublicOpportunityEvaluationJob))
        job.status = "processing"
        job.lease_until = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
        result = process_evaluation_batch(db, batch_size=1)
        assert result == {"claimed": 1, "completed": 1, "retried": 0, "failed": 0}
    with Session(engine) as restarted_db:
        evaluation = restarted_db.scalar(select(PublicOpportunityEvaluation).where(PublicOpportunityEvaluation.owner_user_id == owner))
        assert evaluation is not None and evaluation.score == 50


def test_bounded_owner_enqueue_rotates_across_users_without_starving_late_owners(engine):
    owners = ["rotation-owner-a", "rotation-owner-b", "rotation-owner-c"]
    with Session(engine) as db:
        db.add_all(_ready_profile(owner) for owner in owners)
        db.add(PublicOpportunity(
            source_key="rotation", external_key="one", company="Example", title="Intern",
            description="Public role", location="Mexico", country="Mexico", category="job",
            official_url="https://example.org/rotation/one", status="unknown", evidence_source="",
            evidence_url="https://example.org/rotation/one", payload_hash="9" * 64,
        ))
        db.add_all(Job(
            owner_user_id=owner, source_name="Synthetic", source_url=f"https://example.org/private/{owner}",
            apply_url=f"https://example.org/private/{owner}/apply", opportunity_type="research",
            company="Example", title="Research intern", raw_data_hash="synthetic",
        ) for owner in owners)
        db.commit()
        first_slot = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
        first = enqueue_all_owners(db, max_jobs=2, now=first_slot)
        db.commit()
        second = enqueue_all_owners(db, max_jobs=2, now=first_slot + timedelta(hours=6))
        db.commit()
        queued_owners = set(db.scalars(select(PublicOpportunityEvaluationJob.owner_user_id)))

    assert first["owners"] == second["owners"] == 2
    assert len(queued_owners) == 3


def test_new_opportunity_is_incremental_and_unchanged_data_is_not_rescored(engine, monkeypatch):
    owner = "incremental-public-opportunity-owner"
    calls = []
    monkeypatch.setattr(shared_opportunities, "_profile_evaluation", lambda row, *_args: (
        calls.append(row.id) or {
            "score": row.id, "eligibility_status": "UNKNOWN", "recommendation": "Review",
            "reasons": [], "matched_skills": [], "missing_required_skills": [],
        }
    ))

    def posting(external_key: str, payload_hash: str) -> PublicOpportunity:
        return PublicOpportunity(
            source_key="incremental", external_key=external_key, company="Example", title=external_key,
            description="Public", location="Mexico", country="Mexico", category="job",
            official_url=f"https://example.org/incremental/{external_key}", status="unknown",
            evidence_source="", evidence_url=f"https://example.org/incremental/{external_key}", payload_hash=payload_hash,
        )

    with Session(engine) as db:
        db.add(_ready_profile(owner))
        first = posting("one", "1" * 64)
        db.add(first)
        db.commit()
        enqueue_owner_evaluations(db, owner)
        db.commit()
        assert process_evaluation_batch(db, batch_size=10)["completed"] == 1
        assert calls == [first.id]
        second = posting("two", "2" * 64)
        db.add(second)
        db.commit()
        assert enqueue_owner_evaluations(db, owner) == {"stale": 1, "queued": 1}
        db.commit()
        assert process_evaluation_batch(db, batch_size=10)["completed"] == 1
        assert calls == [first.id, second.id]
        assert process_evaluation_batch(db, batch_size=10)["claimed"] == 0
        assert db.scalar(select(func.count(PublicOpportunityEvaluation.id)).where(
            PublicOpportunityEvaluation.owner_user_id == owner
        )) == 2


def test_profile_version_hash_covers_resume_skill_and_project_evidence(engine):
    from app.services.public_opportunity_evaluations import profile_version

    profile = UserProfile(
        owner_user_id="hash-owner", full_name="Synthetic", degree="Engineering", university="Example",
        graduation_year=2028, gpa=3.5, nationality="Mexico", skills=["Python"],
    )
    resume = ResumeProfile(user_id="hash-owner", skills_json=["Python"], projects_json=[])
    first = profile_version(profile, resume)
    profile.projects = [{"name": "Profile project"}]
    assert first != profile_version(profile, resume)
    profile.projects = []
    resume.projects_json = [{"name": "Robotics project", "technologies": ["Robotics"]}]
    second = profile_version(profile, resume)
    assert first != second


def test_evaluation_expiry_covers_freshness_verification_and_deadline_transitions():
    now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)

    freshness = SimpleNamespace(
        imported_at=None,
        evidence_checked_at=None,
        posted_date=date(2026, 12, 19),
        deadline=None,
    )
    expected_transition = datetime(2026, 12, 27, 0, 0, 0, 1, tzinfo=timezone.utc)
    assert next_valid_until(freshness, now) == expected_transition

    verification = SimpleNamespace(
        imported_at=None,
        evidence_checked_at=now - timedelta(hours=23),
        posted_date=None,
        deadline=None,
    )
    assert next_valid_until(verification, now) == now + timedelta(hours=1, microseconds=1)

    deadline = SimpleNamespace(
        imported_at=None,
        evidence_checked_at=None,
        posted_date=None,
        deadline=date(2026, 12, 26),
    )
    assert next_valid_until(deadline, now) == expected_transition


def test_persistent_evaluation_schema_is_owner_unique_and_additive(engine):
    result = shared_opportunities.validate_evaluation_schema(engine)
    assert result == {"tables": 2, "owner_scoped_unique": True, "profile_values_persisted": False}


def test_revision_43_migration_creates_owner_scoped_tables_and_constraints():
    migration_path = Path(__file__).parents[1] / "alembic" / "versions" / "20261226_43_persistent_public_evaluations.py"
    spec = importlib.util.spec_from_file_location("persistent_evaluations_migration", migration_path)
    migration = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    metadata = MetaData()
    Table("public_opportunities", metadata, Column("id", Integer, primary_key=True))
    Table("jobs", metadata, Column("id", Integer, primary_key=True))
    metadata.create_all(engine)
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migration.upgrade()
    inspector = inspect(engine)
    for table in ("public_opportunity_evaluations", "public_opportunity_evaluation_jobs"):
        assert inspector.has_table(table)
        unique = {tuple(item["column_names"]) for item in inspector.get_unique_constraints(table)}
        assert ("owner_user_id", "public_opportunity_id") in unique
        foreign_keys = inspector.get_foreign_keys(table)
        assert len(foreign_keys) == 1 and foreign_keys[0]["referred_table"] == "public_opportunities"
    assert {item["name"] for item in inspector.get_check_constraints("public_opportunity_evaluation_jobs")} == {
        "ck_public_evaluation_job_status", "ck_public_evaluation_job_attempts_nonnegative",
    }
    engine.dispose()


def test_revision_45_migration_extends_evaluations_and_downgrade_preserves_public_rows():
    migration_path = Path(__file__).parents[1] / "alembic" / "versions" / "20261228_45_private_opportunity_evaluations.py"
    spec = importlib.util.spec_from_file_location("private_evaluations_migration", migration_path)
    migration = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    metadata = MetaData()
    jobs = Table(
        "jobs", metadata, Column("id", Integer, primary_key=True),
        Column("owner_user_id", String(160), nullable=False),
        UniqueConstraint("id", "owner_user_id", name="uq_jobs_id_owner_user"),
    )
    public = Table("public_opportunities", metadata, Column("id", Integer, primary_key=True))
    metadata.create_all(engine)
    with engine.begin() as connection:
        migration_context = MigrationContext.configure(connection)
        with Operations.context(migration_context):
            evaluations = Table(
                "public_opportunity_evaluations", metadata,
                Column("id", Integer, primary_key=True), Column("owner_user_id", String(160), nullable=False),
                Column("public_opportunity_id", Integer, ForeignKey("public_opportunities.id", ondelete="CASCADE"), nullable=False),
                Column("profile_version", String(64), nullable=False), Column("opportunity_version", String(64), nullable=False),
                Column("algorithm_version", String(64), nullable=False), Column("score", Float),
                Column("eligibility_status", String(40), nullable=False), Column("recommendation", String(100), nullable=False),
                Column("result", String, nullable=False), Column("evaluated_at", DateTime, nullable=False), Column("valid_until", DateTime),
                UniqueConstraint("owner_user_id", "public_opportunity_id", name="uq_public_evaluation_owner_opportunity"),
            )
            evaluation_jobs = Table(
                "public_opportunity_evaluation_jobs", metadata,
                Column("id", Integer, primary_key=True), Column("owner_user_id", String(160), nullable=False),
                Column("public_opportunity_id", Integer, ForeignKey("public_opportunities.id", ondelete="CASCADE"), nullable=False),
                Column("profile_version", String(64), nullable=False), Column("opportunity_version", String(64), nullable=False),
                Column("algorithm_version", String(64), nullable=False), Column("status", String(20), nullable=False),
                Column("attempts", Integer, nullable=False), Column("available_at", DateTime, nullable=False),
                Column("lease_until", DateTime), Column("last_error_code", String(80)),
                Column("created_at", DateTime, nullable=False), Column("updated_at", DateTime, nullable=False),
                UniqueConstraint("owner_user_id", "public_opportunity_id", name="uq_public_evaluation_job_owner_opportunity"),
                CheckConstraint("status IN ('queued', 'processing', 'completed', 'failed')", name="ck_public_evaluation_job_status"),
                CheckConstraint("attempts >= 0", name="ck_public_evaluation_job_attempts_nonnegative"),
            )
            metadata.create_all(connection)
            connection.exec_driver_sql("CREATE INDEX ix_public_evaluation_owner_score ON public_opportunity_evaluations(owner_user_id, score)")
            connection.exec_driver_sql("CREATE INDEX ix_public_evaluation_owner_eligibility ON public_opportunity_evaluations(owner_user_id, eligibility_status)")
            connection.exec_driver_sql("CREATE INDEX ix_public_evaluation_job_ready ON public_opportunity_evaluation_jobs(status, available_at, lease_until)")
            connection.exec_driver_sql("CREATE INDEX ix_public_evaluation_job_owner ON public_opportunity_evaluation_jobs(owner_user_id, status)")
            connection.execute(public.insert().values(id=10))
            connection.execute(jobs.insert().values(id=20, owner_user_id="private-owner"))
            connection.execute(text(
                "INSERT INTO public_opportunity_evaluations(id,owner_user_id,public_opportunity_id,profile_version,opportunity_version,algorithm_version,score,eligibility_status,recommendation,result,evaluated_at) "
                "VALUES (1,'public-owner',10,'p','o','a',60,'UNKNOWN','Review','{}',CURRENT_TIMESTAMP)"
            ))
            connection.execute(text(
                "INSERT INTO public_opportunity_evaluation_jobs(id,owner_user_id,public_opportunity_id,profile_version,opportunity_version,algorithm_version,status,attempts,available_at,created_at,updated_at) "
                "VALUES (1,'public-owner',10,'p','o','a','completed',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
            ))
            with Operations.context(MigrationContext.configure(connection)):
                migration.upgrade()
            inspector = inspect(connection)
            for table in ("public_opportunity_evaluations", "public_opportunity_evaluation_jobs"):
                assert {column["name"] for column in inspector.get_columns(table)} >= {"public_opportunity_id", "job_id"}
                assert {tuple(item["constrained_columns"]) for item in inspector.get_foreign_keys(table)} == {
                    ("public_opportunity_id",), ("job_id", "owner_user_id"),
                }
            assert "ck_opportunity_evaluation_one_target" in {item["name"] for item in inspector.get_check_constraints("public_opportunity_evaluations")}
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
            assert connection.execute(text("SELECT count(*) FROM public_opportunity_evaluations")).scalar_one() == 1
            assert connection.execute(text("SELECT count(*) FROM public_opportunity_evaluation_jobs")).scalar_one() == 1
            assert "job_id" not in {column["name"] for column in inspect(connection).get_columns("public_opportunity_evaluations")}
            assert {tuple(item["column_names"]) for item in inspect(connection).get_unique_constraints("jobs")} == {
                ("id", "owner_user_id"),
            }
    engine.dispose()


def test_revision_44_migration_backfills_public_only_revalidation_queue():
    migration_path = Path(__file__).parents[1] / "alembic" / "versions" / "20261227_44_public_revalidation_queue.py"
    spec = importlib.util.spec_from_file_location("public_revalidation_migration", migration_path)
    migration = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    metadata = MetaData()
    public = Table(
        "public_opportunities", metadata,
        Column("id", Integer, primary_key=True),
        Column("payload_hash", String(64), nullable=False),
        Column("status", String(40), nullable=False),
        Column("evidence_checked_at", DateTime(timezone=True)),
    )
    metadata.create_all(engine)
    old_check = datetime(2026, 12, 1, tzinfo=timezone.utc)
    with engine.begin() as connection:
        connection.execute(public.insert(), [
            {"id": 1, "payload_hash": "a" * 64, "status": "open", "evidence_checked_at": old_check},
            {"id": 2, "payload_hash": "b" * 64, "status": "closed", "evidence_checked_at": old_check},
            {"id": 3, "payload_hash": "c" * 64, "status": "unknown", "evidence_checked_at": None},
        ])
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
    inspector = inspect(engine)
    assert inspector.has_table("public_opportunity_revalidation_jobs")
    assert {tuple(item["column_names"]) for item in inspector.get_unique_constraints("public_opportunity_revalidation_jobs")} == {
        ("public_opportunity_id",),
    }
    with engine.connect() as connection:
        rows = connection.execute(text(
            "SELECT public_opportunity_id, available_at FROM public_opportunity_revalidation_jobs "
            "ORDER BY public_opportunity_id"
        )).all()
    assert len(rows) == 3
    by_id = {row.public_opportunity_id: row.available_at for row in rows}
    current = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    assert by_id[1] < current
    assert by_id[2] > current
    engine.dispose()


def test_public_revalidation_queue_is_idempotent_recovers_lease_and_keeps_unknown_unknown(engine, monkeypatch):
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    row = PublicOpportunity(
        source_key="revalidation-test", external_key="r-1", company="Synthetic Company",
        title="Firmware Intern", description="Public firmware role", location="Austin, US",
        country="United States", category="job", official_url="https://example.org/jobs/r-1",
        status="unknown", evidence_source="", evidence_url="https://example.org/jobs/r-1",
        payload_hash="d" * 64,
    )
    with Session(engine) as db:
        db.add(row)
        db.commit()
        first = revalidation.enqueue_public_revalidations(db, limit=10, now=now)
        db.commit()
        second = revalidation.enqueue_public_revalidations(db, limit=10, now=now)
        db.commit()
        assert first["new_rows"] == 1 and second["new_rows"] == 0
        job = db.scalar(select(PublicOpportunityRevalidationJob).where(
            PublicOpportunityRevalidationJob.public_opportunity_id == row.id,
        ))
        assert job is not None and job.status == "queued"
        job.status = "processing"
        job.lease_until = now - timedelta(minutes=1)
        db.commit()

        async def uncertain(*_args, **_kwargs):
            from app.services.verification import VerificationResult

            return VerificationResult(
                "unknown", "partially_verified", "access_restricted",
                "synthetic restriction", row.official_url, now,
            )

        monkeypatch.setattr(revalidation, "verify_official_application", uncertain)
        result = asyncio.run(revalidation.process_public_revalidation_batch(db, batch_size=1, now=now))
        db.refresh(row)
        db.refresh(job)
        assert result == {"claimed": 1, "verified_open": 0, "verified_terminal": 0, "unknown": 1, "failed": 0}
        assert row.status == "unknown" and row.evidence_checked_at is None
        assert job.status == "queued"
        assert job.available_at.replace(tzinfo=timezone.utc) == now + revalidation.UNKNOWN_RETRY_AFTER

        row.payload_hash = "e" * 64
        db.commit()
        changed = revalidation.enqueue_public_revalidations(db, limit=10, now=now)
        db.commit()
        db.refresh(job)
        assert changed["changed_rows"] == 1
        assert job.status == "queued" and job.opportunity_version == row.payload_hash


def test_public_revalidation_uses_bounded_network_concurrency(engine, monkeypatch):
    active = peak = 0
    now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    with Session(engine) as db:
        rows = [PublicOpportunity(
            source_key="parallel-revalidation", external_key=str(index), company="Synthetic Company",
            title=f"Role {index}", description="Public role", location="Canada", country="Canada",
            category="job", official_url=f"https://example.org/parallel/{index}", status="unknown",
            evidence_source="", evidence_url=f"https://example.org/parallel/{index}",
            payload_hash=f"{index + 10:064x}",
        ) for index in range(7)]
        db.add_all(rows)
        db.commit()
        assert revalidation.enqueue_public_revalidations(db, limit=10, now=now)["new_rows"] == 7
        db.commit()

        async def uncertain(*args, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            from app.services.verification import VerificationResult

            return VerificationResult("unknown", "partially_verified", "access_restricted", "fixture", args[0], now)

        monkeypatch.setattr(revalidation, "verify_official_application", uncertain)
        result = asyncio.run(revalidation.process_public_revalidation_batch(db, batch_size=7, now=now))

    assert result["claimed"] == result["unknown"] == 7
    assert 1 < peak <= 5


def test_automation_identity_bootstrap_is_neutral_scoped_and_idempotent(engine, monkeypatch):
    monkeypatch.setattr(settings, "automation_user_id", AUTOMATION_SERVICE_USER_ID)
    monkeypatch.setattr(settings, "primary_user_id", "personal-owner")
    with Session(engine) as db:
        first = ensure_automation_identity(db)
        second = ensure_automation_identity(db)
        assert first["profile_created"] == 1
        assert second["profile_created"] == 0
        profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == AUTOMATION_SERVICE_USER_ID))
        assert profile is not None
        assert profile.full_name == "Internship Radar Automation"
        assert profile.onboarding_status == "SERVICE_ACCOUNT"
        assert profile.notification_email == ""
        assert profile.skills == [] and profile.projects == []
        sources = list(db.scalars(select(CompanySource)))
        assert sources
        assert all(source.owner_user_id == AUTOMATION_SERVICE_USER_ID for source in sources)
        assert all(source.geography_scope == "MX_US_CANADA" for source in sources)
        assert all(not source.notes for source in sources)
