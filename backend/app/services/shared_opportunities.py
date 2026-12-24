"""Project shared catalog rows into the existing per-user Opportunities API."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from app.models import Job, PublicOpportunity, PublicOpportunityTracking, ResumeProfile, UserProfile
from app.schemas.opportunities import OpportunityInput
from app.services import opportunity_dashboard as dashboard
from app.services.scoring import analyze_job

OVERLAY_FIELDS = frozenset({
    "notes", "status", "priority", "favorite", "compatibility_notes",
    "international_eligibility", "eligibility_notes", "funding", "funding_notes",
    "recommendation_letters", "recommendation_notes", "undergraduate_eligible",
    "citizenship_restriction", "host_required", "required_documents", "deadline_notes",
    "research_areas", "lab", "professor",
})


def validate_tracking_schema(engine) -> dict[str, int | bool]:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "public_opportunity_tracking" not in tables:
        raise RuntimeError("User-scoped tracking migration has not been applied")
    columns = {column["name"] for column in inspector.get_columns("public_opportunity_tracking")}
    expected = {"id", "owner_user_id", "public_opportunity_id", "materialized_job_id", "details", "created_at", "updated_at"}
    if columns != expected:
        raise RuntimeError("User-scoped tracking schema does not match the reviewed model")
    unique = {tuple(item["column_names"]): item["name"] for item in inspector.get_unique_constraints("public_opportunity_tracking")}
    if ("owner_user_id", "public_opportunity_id") not in unique:
        raise RuntimeError("Tracking rows are not unique per user and shared opportunity")
    foreign_keys = {tuple(item["constrained_columns"]): item["referred_table"] for item in inspector.get_foreign_keys("public_opportunity_tracking")}
    if foreign_keys != {("public_opportunity_id",): "public_opportunities", ("materialized_job_id",): "jobs"}:
        raise RuntimeError("Unexpected user tracking relationships")
    if engine.dialect.name == "postgresql":
        with engine.connect() as connection:
            allowed = connection.execute(text(
                "SELECT has_table_privilege(current_user, 'public_opportunity_tracking', 'SELECT'), "
                "has_table_privilege(current_user, 'public_opportunity_tracking', 'INSERT'), "
                "has_table_privilege(current_user, 'public_opportunity_tracking', 'UPDATE')"
            )).one()
        if not all(allowed):
            raise RuntimeError("Database role lacks SELECT/INSERT/UPDATE on user-scoped tracking")
    return {"columns": len(columns), "owner_scoped_unique": True, "foreign_keys": len(foreign_keys)}


def _city(location: str, country: str) -> str:
    if not location:
        return "Unknown"
    if country == "Mexico":
        if re.search(r"(?i)\bguadalajara\b", location):
            return "Guadalajara"
        if re.search(r"(?i)\btlaquepaque\b", location):
            return "Tlaquepaque"
    first = re.split(r"[,;|]", location, maxsplit=1)[0].strip()
    first = re.split(r"\s[-–]\s", first, maxsplit=1)[0].strip()
    return first[:140] or "Unknown"


def _tracking(db: Session, owner: str, public_id: int, *, create: bool = False) -> PublicOpportunityTracking | None:
    if db.bind and db.bind.dialect.name == "postgresql":
        key = int.from_bytes(hashlib.sha256(f"public-opportunity:{owner}:{public_id}".encode()).digest()[:8], "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    record = db.scalar(select(PublicOpportunityTracking).where(
        PublicOpportunityTracking.owner_user_id == owner,
        PublicOpportunityTracking.public_opportunity_id == public_id,
    ))
    if record is None and create:
        record = PublicOpportunityTracking(owner_user_id=owner, public_opportunity_id=public_id, details={})
        db.add(record)
        db.flush()
    return record


def _public_input(row: PublicOpportunity, details: dict | None = None) -> OpportunityInput:
    details = details or {}
    country = row.country or "Unknown"
    if country == "Unknown" and re.search(r"(?i)(guadalajara|jalisco|,\s*mexico\b)", row.location or ""):
        country = "Mexico"
    category = (row.category or "job").casefold()
    program_type = "Research Internship" if category == "research" else "Fellowship" if category == "ai_fellowship" else "Industry Internship"
    status = {"open": "Open", "closed": "Closed", "active": "Open", "expired": "Closed"}.get((row.status or "unknown").casefold(), "Unknown")
    return OpportunityInput.model_construct(
        program=row.title,
        organization=row.company,
        country=country,
        city=_city(row.location or "", country),
        official_url=row.official_url,
        application_url=row.official_url,
        description=row.description or "",
        research_areas=[], lab="", professor="", notes="",
        program_type=program_type,
        employment_type="Internship" if category == "job" else program_type,
        compatibility_level="Unknown", compatibility_notes="",
        international_eligibility="Unknown", eligibility_notes="",
        funding=["Unknown"], funding_notes="", recommendation_letters="Unknown", recommendation_notes="",
        status=status, priority="Medium", favorite=False, undergraduate_eligible="Unknown",
        citizenship_restriction="Unknown", host_required="Unknown", required_documents=[],
        deadline=row.deadline, deadline_at=None, deadline_notes="",
        supporting_urls=[row.evidence_url] if row.evidence_url else [],
    ).model_copy(update={key: value for key, value in details.items() if key in OVERLAY_FIELDS})


def _profile_evaluation(row: PublicOpportunity, profile: UserProfile | None, resume: ResumeProfile | None) -> dict:
    if profile is None:
        return {"score": None, "eligibility_status": "UNKNOWN", "recommendation": "Review profile", "reasons": ["Complete a profile to calculate a personal match."], "matched_skills": [], "missing_required_skills": []}
    job = Job(
        title=row.title,
        company=row.company,
        country=row.country or "Unknown",
        location=row.location or "",
        description=row.description or "",
        requirements="",
        preferred_qualifications="",
        opportunity_type="research" if row.category == "research" else "job",
        employment_type="Internship" if row.category in {"job", "research"} else row.category,
        remote_type="Remote" if re.search(r"(?i)\bremote\b", row.location or "") else "On-site",
        official_status=(row.status or "unknown").casefold(),
        verification_status="verified" if row.evidence_checked_at and row.status in {"open", "closed", "active", "expired"} else "unverified",
        verification_method="public_catalog",
        verified_from_source=row.evidence_source or "",
        source_url=row.evidence_url or row.official_url,
        last_verified_at=row.evidence_checked_at,
        is_active=row.status in {"open", "active"},
        status="active" if row.status in {"open", "active"} else "saved",
        first_seen_at=row.imported_at,
        last_checked_at=row.evidence_checked_at,
        research_areas=[],
    )
    analysis = analyze_job(job, profile, resume)
    reasons = list(dict.fromkeys(analysis.positive_reasons + analysis.risk_flags + analysis.blocker_reasons))[:8]
    return {
        "score": round(analysis.effective_score),
        "eligibility_status": analysis.eligibility_status,
        "recommendation": analysis.recommendation,
        "reasons": reasons,
        "matched_skills": analysis.matched_skills,
        "missing_required_skills": analysis.missing_required_skills,
    }


def _as_dashboard_row(row: PublicOpportunity, record: PublicOpportunityTracking | None, profile: UserProfile | None = None, resume: ResumeProfile | None = None) -> dict:
    details = record.details or {} if record else {}
    value = _public_input(row, details).model_dump(mode="json")
    evaluation = _profile_evaluation(row, profile, resume)
    score = evaluation["score"]
    compatibility = "Unknown" if score is None else "Strong" if score >= 75 else "Partial" if score >= 50 else "Low"
    value.update(
        id=-row.id,
        location=row.location or "",
        fit_score=score,
        fit_reasons=evaluation["reasons"],
        compatibility_level=compatibility,
        profile_evaluation=evaluation,
        created_at=row.imported_at.isoformat(),
        updated_at=(record.updated_at if record else row.imported_at).isoformat(),
        provenance={"kind": "shared_public_catalog", "verified_on": row.evidence_checked_at.isoformat() if row.evidence_checked_at else None, "urls": [row.evidence_url] if row.evidence_url else [], "note": row.status},
        materialized_job_id=record.materialized_job_id if record else None,
    )
    return value


def list_for_owner(db: Session, owner: str, existing_jobs: list[dict]) -> list[dict]:
    profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
    resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
    records = db.scalars(select(PublicOpportunityTracking).where(PublicOpportunityTracking.owner_user_id == owner)).all()
    by_public_id = {record.public_opportunity_id: record for record in records}
    materialized = {record.materialized_job_id for record in records if record.materialized_job_id is not None}
    visible_job_ids = {item["id"] for item in existing_jobs}
    rows = db.scalars(select(PublicOpportunity).order_by(PublicOpportunity.id)).all()
    shared = []
    for row in rows:
        record = by_public_id.get(row.id)
        if record and record.materialized_job_id in visible_job_ids:
            continue
        shared.append(_as_dashboard_row(row, record, profile, resume))
    return existing_jobs + shared


def get_for_owner(db: Session, owner: str, encoded_id: int) -> tuple[PublicOpportunity, PublicOpportunityTracking | None] | None:
    row = db.get(PublicOpportunity, -encoded_id) if encoded_id < 0 else None
    if row is None:
        return None
    return row, _tracking(db, owner, row.id)


def project_for_owner(db: Session, owner: str, row: PublicOpportunity, record: PublicOpportunityTracking | None) -> dict:
    profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
    resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
    return _as_dashboard_row(row, record, profile, resume)


def update_assessment(db: Session, owner: str, row: PublicOpportunity, value: OpportunityInput) -> dict:
    record = _tracking(db, owner, row.id, create=True)
    details = dict(record.details or {})
    submitted = value.model_dump(mode="json")
    for key in OVERLAY_FIELDS:
        if key in submitted:
            details[key] = submitted[key]
    record.details = details
    record.updated_at = datetime.now(timezone.utc)
    db.flush()
    return project_for_owner(db, owner, row, record)


def set_favorite(db: Session, owner: str, row: PublicOpportunity, favorite: bool) -> dict:
    record = _tracking(db, owner, row.id, create=True)
    record.details = (record.details or {}) | {"favorite": favorite}
    record.updated_at = datetime.now(timezone.utc)
    db.flush()
    return project_for_owner(db, owner, row, record)


def apply(db: Session, owner: str, row: PublicOpportunity) -> dict:
    record = _tracking(db, owner, row.id, create=True)
    if record.materialized_job_id:
        job = dashboard.get_job(db, owner, record.materialized_job_id)
    else:
        value = _public_input(row, record.details or {}).model_copy(update={"status": "Applied"})
        job, _ = dashboard.save(db, owner, value)
        job.opportunity_type = "research" if row.category == "research" else "job"
        record.materialized_job_id = job.id
    if job is None:
        raise RuntimeError("The user's application job could not be loaded")
    record.details = (record.details or {}) | {"status": "Applied"}
    record.updated_at = datetime.now(timezone.utc)
    dashboard.sync_application(db, job, owner, "Applied")
    db.flush()
    return project_for_owner(db, owner, row, record)
