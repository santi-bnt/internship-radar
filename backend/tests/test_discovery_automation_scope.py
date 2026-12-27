from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.db.session import Base
from app.jobs import refresh
from app.models import CompanySource, Job, UserProfile
from app.services.public_opportunity_catalog import export_public_opportunities
from app.services.search_criteria import is_guadalajara_metro
from app.sources.base import NormalizedJob


def _profile(owner: str, name: str) -> UserProfile:
    return UserProfile(
        owner_user_id=owner,
        full_name=name,
        degree="Engineering",
        university="Example University",
        graduation_year=2028,
        gpa=3.5,
        nationality="Mexican",
        citizenship_country="Mexico",
        work_authorized_countries=["Mexico"],
        countries_to_search=["Mexico", "United States", "Canada"],
        skills=["C++", "Python", "Embedded Systems"],
    )


def _posting() -> NormalizedJob:
    return NormalizedJob(
        external_id="synthetic-req-1",
        source_name="Synthetic Official ATS",
        source_url="https://jobs.example/",
        company="Synthetic Systems",
        title="Embedded Systems Intern",
        location="Guadalajara, Jalisco, Mexico",
        country="Mexico",
        remote_type="On-site",
        employment_type="Internship",
        duration="12 weeks",
        description="Public internship listing for embedded C++ and firmware.",
        requirements="C++ and embedded systems",
        preferred_qualifications="Python",
        apply_url="https://jobs.example/req/synthetic-req-1",
        posting_url="https://jobs.example/req/synthetic-req-1",
        application_url="https://jobs.example/req/synthetic-req-1",
        application_url_source="OFFICIAL_ATS",
        application_url_status="DISCOVERED",
        application_url_last_verified_at=None,
        application_url_diagnostic="",
        posted_at=datetime.now(timezone.utc),
        official_apply_url="https://jobs.example/req/synthetic-req-1",
        discovered_from_source="Synthetic Official ATS",
        official_status="unknown",
        verification_status="unverified",
        raw_data_hash="a" * 64,
    )


def test_scheduled_discovery_uses_only_the_explicit_automation_owner(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(refresh, "create_adapter", lambda *_args, **_kwargs: SimpleNamespace())
    try:
        with Session(engine) as db:
            # Insert the unrelated profile first to reproduce the old arbitrary
            # LIMIT 1 behavior deterministically.
            db.add_all([
                _profile("unrelated-user", "Unrelated Candidate"),
                _profile("automation-user", "Neutral Automation"),
                CompanySource(
                    owner_user_id="unrelated-user", company="Other Systems", source_type="official_ats",
                    source_identifier="other", source_url="https://other.example/", registry_type="OFFICIAL_ATS",
                ),
                CompanySource(
                    owner_user_id="automation-user", company="Synthetic Systems", source_type="official_ats",
                    source_identifier="synthetic", source_url="https://jobs.example/", registry_type="OFFICIAL_ATS",
                ),
            ])
            db.flush()
            automation_source = db.scalar(select(CompanySource).where(CompanySource.owner_user_id == "automation-user"))
            assert automation_source is not None
            db.info["owner_user_id"] = "automation-user"

            result = asyncio.run(refresh.refresh_all_sources(
                db,
                injected_jobs={automation_source.id: [_posting()]},
                send_notifications=False,
            ))
            db.commit()

            rows = list(db.scalars(select(Job)))
            assert result["jobs_created"] == 1
            assert len(rows) == 1
            assert rows[0].owner_user_id == "automation-user"
            payload = export_public_opportunities(
                db, owner_user_id="automation-user", enforce_automation_scope=True,
            )
            assert payload["count"] == 1
            assert payload["opportunities"][0]["official_url"] == "https://jobs.example/req/synthetic-req-1"
    finally:
        engine.dispose()


def test_guadalajara_metro_does_not_treat_all_of_jalisco_as_zmg():
    assert is_guadalajara_metro("Guadalajara, Jalisco, Mexico")
    assert is_guadalajara_metro("Zapopan, Jalisco, Mexico")
    assert not is_guadalajara_metro("Puerto Vallarta, Jalisco, Mexico")
    assert not is_guadalajara_metro("Jalisco, Mexico")
