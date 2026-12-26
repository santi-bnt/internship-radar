from datetime import date, datetime, timezone
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.db.session import Base
from app.models import Application, CompanySource, Job, PublicOpportunity, PublicOpportunityTracking, ResumeProfile, UserProfile
from app.schemas.opportunities import OpportunityInput
from app.services import shared_opportunities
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
            skills=[], work_authorized_countries=[],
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
        other_owner = shared_opportunities.list_for_owner(db, "candidate-b", [])[0]
        first_owner = shared_opportunities.list_for_owner(db, "candidate-a", [])[0]
        assert first["id"] == -row.id
        assert second["country"] == "Mexico" and second["city"] == "Guadalajara"
        assert second["fit_score"] is not None and second["fit_score"] > other_owner["fit_score"]
        assert second["profile_evaluation"]["eligibility_status"] == "ELIGIBLE"
        assert other_owner["profile_evaluation"]["eligibility_status"] != "ELIGIBLE"
        assert first_owner["favorite"] is True and first_owner["notes"] == "private note A"
        assert other_owner["favorite"] is False and other_owner["notes"] == ""
        assert other_owner["fit_score"] != second["fit_score"]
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


def test_unified_dashboard_summary_handles_full_catalog_without_n_plus_one(monkeypatch):
    monkeypatch.setattr(shared_opportunities, "_schedule_owner_recommendation_warm", lambda _owner: None)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = datetime.now(timezone.utc)
    rows = []
    countries = ["Mexico"] * 44 + ["United States"] * 356 + ["Canada"] * 291 + ["Remote"] * 83 + ["Unknown"] * 637 + ["Switzerland"]
    for index, country in enumerate(countries):
        location = "Guadalajara, Jalisco, Mexico" if index < 22 else "Monterrey, Mexico" if index < 44 else country
        is_verified_open = index < 200
        rows.append(PublicOpportunity(
            source_key="Performance fixture", external_key=f"catalog-{index}",
            company=f"Company {index % 40}", title=f"Opportunity {index}",
            description="Public description", location=location, country=country,
            category="research" if index % 4 == 0 else "job",
            official_url=f"https://example.org/opportunities/{index}", status="open" if is_verified_open else "unknown",
            evidence_source="Official careers page" if is_verified_open else "",
            evidence_url=f"https://example.org/opportunities/{index}",
            evidence_checked_at=now if is_verified_open else None, payload_hash=f"{index:064x}",
        ))
    with Session(engine) as db:
        db.add_all(rows)
        db.commit()

    calls = 0
    original = shared_opportunities._profile_evaluation

    def counted(row, profile, resume):
        nonlocal calls
        calls += 1
        return original(row, profile, resume)

    monkeypatch.setattr(shared_opportunities, "_profile_evaluation", counted)
    selects = 0

    def count_selects(_connection, _cursor, statement, _parameters, _context, _executemany):
        nonlocal selects
        if statement.lstrip().upper().startswith("SELECT"):
            selects += 1

    event.listen(engine, "before_cursor_execute", count_selects)
    try:
        with Session(engine) as db:
            first = shared_opportunities.summary_for_owner(db, "performance-user")
            first_selects = selects
            second = shared_opportunities.summary_for_owner(db, "performance-user")
    finally:
        event.remove(engine, "before_cursor_execute", count_selects)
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
    assert first["recommendations_status"] == "calculating"
    assert second["recommendations_status"] == "calculating"
    assert calls == 0
    assert first_selects <= 8
    assert selects - first_selects <= 8


def test_dashboard_recommendation_warm_uses_mapped_private_job_urls(monkeypatch, caplog):
    class Result:
        def __init__(self, rows):
            self.rows = rows

        def yield_per(self, _size):
            return iter(self.rows)

        def __iter__(self):
            return iter(self.rows)

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        @staticmethod
        def scalar(_statement):
            return None

        @staticmethod
        def execute(statement):
            if "FROM jobs" in str(statement):
                return Result([("https://example.org/private-role", "", "", "")])
            return Result([])

    monkeypatch.setattr(shared_opportunities, "SessionLocal", Session)
    with caplog.at_level("INFO", logger="internship_radar.scoring"):
        shared_opportunities._warm_owner_recommendations("worker-regression")

    assert "operation=dashboard_recommendation_warm records=0" in caplog.text
    assert "dashboard_recommendation_warm failed" not in caplog.text


@pytest.mark.parametrize("size", [1412, 5000, 10000])
def test_large_catalog_projection_reuses_owner_score_cache(size, monkeypatch):
    monkeypatch.setattr(shared_opportunities, "_schedule_owner_recommendation_warm", lambda _owner: None)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    owner = f"cache-regression-{size}"
    with Session(engine) as db:
        db.add_all(PublicOpportunity(
            source_key="Synthetic cache regression", external_key=f"{size}-{index}",
            company=f"Company {index % 50}", title=f"Opportunity {index}",
            description="Public opportunity", location="Mexico", country="Mexico", category="job",
            official_url=f"https://example.org/cache-regression/{size}/{index}", status="unknown",
            evidence_source="", evidence_url=f"https://example.org/cache-regression/{size}/{index}",
            payload_hash=f"{index:064x}",
        ) for index in range(size))
        db.commit()

    calls = 0
    original = shared_opportunities._profile_evaluation

    def counted(row, profile, resume):
        nonlocal calls
        calls += 1
        return original(row, profile, resume)

    monkeypatch.setattr(shared_opportunities, "_profile_evaluation", counted)
    selects = 0

    def count_selects(_connection, _cursor, statement, _parameters, _context, _executemany):
        nonlocal selects
        if statement.lstrip().upper().startswith("SELECT"):
            selects += 1

    event.listen(engine, "before_cursor_execute", count_selects)
    try:
        with Session(engine) as db:
            summary = shared_opportunities.summary_for_owner(db, owner)
            summary_selects = selects
            assert summary["total_unique"] == size
            assert summary["recommendations_status"] == "calculating"
            assert calls == 0
            page = shared_opportunities.page_for_owner(db, owner, filters={"country": "Mexico"}, page_size=24)
            page_selects = selects - summary_selects
            assert page["total"] == size and len(page["items"]) == 24
            assert calls == size
            warm_page = shared_opportunities.page_for_owner(db, owner, filters={"country": "Mexico"}, page_size=24)
            assert warm_page["total"] == page["total"]
            assert [item["id"] for item in warm_page["items"]] == [item["id"] for item in page["items"]]
            assert calls == size
            assert summary_selects <= 8 and page_selects <= 8
    finally:
        event.remove(engine, "before_cursor_execute", count_selects)
        engine.dispose()
        with shared_opportunities._EVALUATION_CACHE_LOCK:
            for key in list(shared_opportunities._EVALUATION_CACHE):
                if key[0] == owner:
                    del shared_opportunities._EVALUATION_CACHE[key]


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


def test_dashboard_recommendations_match_opportunities_ranking_when_cache_is_ready(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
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

    try:
        with Session(engine) as db:
            profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
            rows = db.scalars(select(PublicOpportunity).order_by(PublicOpportunity.id)).all()
            for row in rows:
                shared_opportunities._cached_profile_evaluation(owner, row, profile, None)
            summary = shared_opportunities.summary_for_owner(db, owner)
            page = shared_opportunities.page_for_owner(db, owner, page_size=24)
            assert summary["recommendations_status"] == "ready"
            assert [item["id"] for item in summary["best_matches"]] == [item["id"] for item in page["items"]]
            assert summary["total_unique"] == page["total"] == 2
    finally:
        with shared_opportunities._EVALUATION_CACHE_LOCK:
            for key in list(shared_opportunities._EVALUATION_CACHE):
                if key[0] == owner:
                    del shared_opportunities._EVALUATION_CACHE[key]
            shared_opportunities._OWNER_EVALUATION_VERSION.pop(owner, None)
        engine.dispose()


def test_profile_evaluation_cache_evicts_old_entries_to_stay_bounded(monkeypatch):
    calls = 0
    original = shared_opportunities._profile_evaluation

    def counted(row, profile, resume):
        nonlocal calls
        calls += 1
        return original(row, profile, resume)

    monkeypatch.setattr(shared_opportunities, "_profile_evaluation", counted)
    owner = "bounded-cache-test"
    first_row = None
    for row_id in range(shared_opportunities._EVALUATION_CACHE_LIMIT + 1):
        row = SimpleNamespace(id=row_id, payload_hash=str(row_id))
        if first_row is None:
            first_row = row
        shared_opportunities._cached_profile_evaluation(owner, row, None, None)

    try:
        cache_entries = [
            key for key in shared_opportunities._EVALUATION_CACHE
            if key[0] == owner
        ]
        assert len(cache_entries) == shared_opportunities._EVALUATION_CACHE_LIMIT
        assert calls == shared_opportunities._EVALUATION_CACHE_LIMIT + 1
        shared_opportunities._cached_profile_evaluation(owner, first_row, None, None)
        assert calls == shared_opportunities._EVALUATION_CACHE_LIMIT + 2
    finally:
        with shared_opportunities._EVALUATION_CACHE_LOCK:
            for key in list(shared_opportunities._EVALUATION_CACHE):
                if key[0] == owner:
                    del shared_opportunities._EVALUATION_CACHE[key]


def test_profile_evaluation_cache_invalidates_owner_on_profile_version_change(monkeypatch):
    calls = 0

    def counted(_row, _profile, _resume):
        nonlocal calls
        calls += 1
        return {"score": calls}

    monkeypatch.setattr(shared_opportunities, "_profile_evaluation", counted)
    owner = "profile-version-cache-test"
    row = SimpleNamespace(id=1, payload_hash="versioned")
    profile = SimpleNamespace(updated_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    try:
        assert shared_opportunities._cached_profile_evaluation(owner, row, profile, None)["score"] == 1
        assert shared_opportunities._cached_profile_evaluation(owner, row, profile, None)["score"] == 1
        profile.updated_at = datetime(2026, 12, 2, tzinfo=timezone.utc)
        assert shared_opportunities._cached_profile_evaluation(owner, row, profile, None)["score"] == 2
        assert calls == 2
        assert len([key for key in shared_opportunities._EVALUATION_CACHE if key[0] == owner]) == 1
    finally:
        with shared_opportunities._EVALUATION_CACHE_LOCK:
            for key in list(shared_opportunities._EVALUATION_CACHE):
                if key[0] == owner:
                    del shared_opportunities._EVALUATION_CACHE[key]
            shared_opportunities._OWNER_EVALUATION_VERSION.pop(owner, None)


def test_profile_evaluation_cache_coalesces_same_key_concurrently(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock
    import time

    calls = 0
    calls_lock = Lock()
    barrier = Barrier(6)

    def counted(_row, _profile, _resume):
        nonlocal calls
        with calls_lock:
            calls += 1
        time.sleep(0.03)
        return {"score": 77}

    monkeypatch.setattr(shared_opportunities, "_profile_evaluation", counted)
    owner = "singleflight-cache-test"
    row = SimpleNamespace(id=1, payload_hash="same-key")

    def evaluate():
        barrier.wait(timeout=2)
        return shared_opportunities._cached_profile_evaluation(owner, row, None, None)

    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: evaluate(), range(6)))
        assert results == [{"score": 77}] * 6
        assert calls == 1
    finally:
        with shared_opportunities._EVALUATION_CACHE_LOCK:
            shared_opportunities._EVALUATION_CACHE.pop((owner, row.id, row.payload_hash, "", ""), None)
            shared_opportunities._OWNER_EVALUATION_VERSION.pop(owner, None)


def test_profile_version_index_is_bounded(monkeypatch):
    monkeypatch.setattr(shared_opportunities, "_OWNER_EVALUATION_VERSION_LIMIT", 2)
    monkeypatch.setattr(shared_opportunities, "_profile_evaluation", lambda *_: {"score": 50})
    owners = ["version-index-a", "version-index-b", "version-index-c"]
    try:
        for index, owner in enumerate(owners):
            row = SimpleNamespace(id=index + 1, payload_hash="bounded")
            shared_opportunities._cached_profile_evaluation(owner, row, None, None)
        assert len(shared_opportunities._OWNER_EVALUATION_VERSION) <= 2
    finally:
        with shared_opportunities._EVALUATION_CACHE_LOCK:
            for owner in owners:
                shared_opportunities._OWNER_EVALUATION_VERSION.pop(owner, None)
                for key in list(shared_opportunities._EVALUATION_CACHE):
                    if key[0] == owner:
                        shared_opportunities._EVALUATION_CACHE.pop(key, None)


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
