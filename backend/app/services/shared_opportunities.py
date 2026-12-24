"""Project shared catalog rows into the existing per-user Opportunities API."""
from __future__ import annotations

import hashlib
import re
import threading
import unicodedata
from collections import OrderedDict, Counter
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

_EVALUATION_CACHE: OrderedDict[tuple[str, int, str, str, str], dict] = OrderedDict()
_EVALUATION_CACHE_LOCK = threading.RLock()
_EVALUATION_CACHE_LIMIT = 20_000


def _timestamp(value) -> str:
    return value.isoformat() if value is not None else ""


def _cached_profile_evaluation(owner: str, row: PublicOpportunity, profile: UserProfile | None, resume: ResumeProfile | None) -> dict:
    key = (owner, row.id, row.payload_hash, _timestamp(getattr(profile, "updated_at", None)), _timestamp(getattr(resume, "updated_at", None)))
    with _EVALUATION_CACHE_LOCK:
        cached = _EVALUATION_CACHE.get(key)
        if cached is not None:
            _EVALUATION_CACHE.move_to_end(key)
            return cached
        evaluation = _profile_evaluation(row, profile, resume)
        _EVALUATION_CACHE[key] = evaluation
        _EVALUATION_CACHE.move_to_end(key)
        while len(_EVALUATION_CACHE) > _EVALUATION_CACHE_LIMIT:
            _EVALUATION_CACHE.popitem(last=False)
        return evaluation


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


def _as_dashboard_row(row: PublicOpportunity, record: PublicOpportunityTracking | None, profile: UserProfile | None = None, resume: ResumeProfile | None = None, *, owner: str = "") -> dict:
    details = record.details or {} if record else {}
    value = _public_input(row, details).model_dump(mode="json")
    evaluation = _cached_profile_evaluation(owner, row, profile, resume) if owner else _profile_evaluation(row, profile, resume)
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


def _project_for_owner(db: Session, owner: str, existing_jobs: list[dict]) -> tuple[list[dict], list[PublicOpportunity]]:
    profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
    resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
    records = db.scalars(select(PublicOpportunityTracking).where(PublicOpportunityTracking.owner_user_id == owner)).all()
    by_public_id = {record.public_opportunity_id: record for record in records}
    private_urls = {
        dashboard.canonical_url(str(item.get("official_url") or ""))
        for item in existing_jobs
        if item.get("official_url")
    }
    rows = db.scalars(select(PublicOpportunity).order_by(PublicOpportunity.id)).all()
    shared = []
    visible_rows = []
    for row in rows:
        if dashboard.canonical_url(row.official_url) in private_urls:
            continue
        visible_rows.append(row)
        record = by_public_id.get(row.id)
        shared.append(_as_dashboard_row(row, record, profile, resume, owner=owner))
    return existing_jobs + shared, visible_rows


def list_for_owner(db: Session, owner: str, existing_jobs: list[dict]) -> list[dict]:
    return _project_for_owner(db, owner, existing_jobs)[0]


def _country_group(value: str, location: str = "") -> str:
    normalized = re.sub(r"\s+", " ", value or "").strip().casefold()
    if normalized in {"mexico", "méxico", "mx"}:
        return "Mexico"
    if normalized in {"united states", "united states of america", "usa", "us", "u.s.", "u.s.a."}:
        return "United States"
    if normalized in {"canada", "ca"}:
        return "Canada"
    if normalized in _EUROPE_COUNTRIES:
        return "Europe"
    if normalized in {"remote", "worldwide", "global"}:
        return "Remote"
    if normalized in {"", "unknown", "unspecified"}:
        if re.search(r"(?i)(guadalajara|jalisco|,\s*mexico\b)", location or ""):
            return "Mexico"
        return "Unknown"
    return "Other"


_GUADALAJARA_METRO = re.compile(r"(?i)\b(guadalajara|zapopan|tlaquepaque|tonal[aá]|tlajomulco(?: de z[uú][ñn]iga)?|el salto)\b")
_EUROPE_COUNTRIES = {
    "switzerland", "germany", "france", "united kingdom", "uk", "netherlands", "belgium", "spain", "italy",
    "sweden", "norway", "denmark", "finland", "austria", "ireland", "portugal", "poland", "czechia",
    "czech republic", "greece", "hungary", "romania", "iceland", "luxembourg", "estonia", "latvia", "lithuania",
    "slovenia", "slovakia", "croatia", "bulgaria", "cyprus", "malta", "serbia", "ukraine", "turkey",
}


def summary_for_owner(db: Session, owner: str, existing_jobs: list[dict] | None = None) -> dict:
    """Return bounded dashboard aggregates from the same owner-scoped projection as Opportunities."""
    private = existing_jobs if existing_jobs is not None else dashboard.list_opportunities(db, owner)
    items, public_rows = _project_for_owner(db, owner, private)
    countries: Counter[str] = Counter()
    categories: Counter[str] = Counter()
    guadalajara_zmg = 0
    for item in items:
        country = _country_group(str(item.get("country") or ""), str(item.get("location") or ""))
        countries[country] += 1
        program_type = str(item.get("program_type") or "").casefold()
        category = "Research" if "research" in program_type else "Industry" if program_type else "Other"
        categories[category] += 1
        if country == "Mexico" and _GUADALAJARA_METRO.search(f"{item.get('city', '')} {item.get('location', '')}"):
            guadalajara_zmg += 1
    verified_open = sum(
        1 for row in public_rows
        if (row.status or "").casefold() in {"open", "active"} and row.evidence_checked_at is not None and bool(row.evidence_source)
    )
    unknown_status = sum(
        1 for row in public_rows
        if (row.status or "unknown").casefold() not in {"open", "active", "closed", "expired"}
        or row.evidence_checked_at is None
        or not row.evidence_source
    )
    ordered = sorted(items, key=lambda item: (item.get("fit_score") if item.get("fit_score") is not None else -1, str(item.get("program") or "")), reverse=True)
    recent = sorted(items, key=lambda item: str(item.get("created_at") or ""), reverse=True)
    display = lambda item: {
        "id": item["id"], "program": item.get("program", ""), "organization": item.get("organization", ""),
        "country": item.get("country", "Unknown"), "city": item.get("city", "Unknown"),
        "program_type": item.get("program_type", "Unknown"), "status": item.get("status", "Unknown"),
        "fit_score": item.get("fit_score"),
        "eligibility_status": (item.get("profile_evaluation") or {}).get("eligibility_status", "UNKNOWN"),
        "official_url": item.get("official_url", ""),
    }
    return {
        "total_unique": len(items),
        "private_unique": len(private),
        "shared_unique": max(0, len(items) - len(private)),
        "by_country": dict(countries),
        "by_category": dict(categories),
        "guadalajara_zmg": guadalajara_zmg,
        "public_verified_open": verified_open,
        "public_unknown_status_or_evidence": unknown_status,
        "favorites": sum(bool(item.get("favorite")) for item in items),
        "best_matches": [display(item) for item in ordered[:6]],
        "recent": [display(item) for item in recent[:6]],
    }


def page_for_owner(
    db: Session,
    owner: str,
    *,
    existing_jobs: list[dict] | None = None,
    query: str = "",
    filters: dict[str, str] | None = None,
    sort: str = "Best Match",
    page: int = 1,
    page_size: int = 24,
) -> dict:
    """Filter one owner projection and return only the requested page."""
    items = list_for_owner(db, owner, existing_jobs if existing_jobs is not None else dashboard.list_opportunities(db, owner))
    normalize = lambda value: "".join(
        character for character in unicodedata.normalize("NFD", str(value or ""))
        if unicodedata.category(character) != "Mn"
    ).casefold()
    terms = [term for term in normalize(query).strip().split() if term]
    selected = filters or {}
    filtered = []
    for item in items:
        haystack = normalize(" ".join(str(value or "") for value in (
            item.get("program"), item.get("organization"), item.get("country"), item.get("city"), item.get("location"),
            *(item.get("research_areas") or []), item.get("lab"), item.get("professor"), item.get("description"),
            item.get("international_eligibility"), item.get("eligibility_notes"), item.get("notes"),
        )))
        if not all(term in haystack for term in terms):
            continue
        matches = True
        for key, expected in selected.items():
            if not expected:
                continue
            if key == "country":
                group = _country_group(str(item.get("country") or ""), str(item.get("location") or ""))
                matches = group not in {"Mexico", "United States", "Canada", "Europe"} if expected == "Other" else group == expected
            elif key == "favorite":
                matches = bool(item.get("favorite"))
            elif key == "profile_eligibility":
                matches = (item.get("profile_evaluation") or {}).get("eligibility_status") == expected
            else:
                actual = item.get(key)
                matches = expected in actual if isinstance(actual, list) else actual == expected
            if not matches:
                break
        if matches:
            filtered.append(item)

    def timestamp(item, field):
        value = item.get(field)
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if value else 0
        except (AttributeError, ValueError, OverflowError):
            return 0

    if sort == "Deadline":
        filtered.sort(key=lambda item: (timestamp(item, "deadline_at") or timestamp(item, "deadline") or float("inf"), item.get("program", "")))
    elif sort == "Priority":
        priorities = ["Very High", "High", "Medium", "Low"]
        filtered.sort(key=lambda item: (priorities.index(item.get("priority")) if item.get("priority") in priorities else -1, item.get("program", "")))
    elif sort == "Recently Added":
        filtered.sort(key=lambda item: (-timestamp(item, "created_at"), item.get("program", "")))
    elif sort == "Recently Updated":
        filtered.sort(key=lambda item: (-timestamp(item, "updated_at"), item.get("program", "")))
    elif sort == "Country":
        filtered.sort(key=lambda item: (str(item.get("country") or "").casefold(), item.get("program", "")))
    elif sort == "University":
        filtered.sort(key=lambda item: (str(item.get("organization") or "").casefold(), item.get("program", "")))
    else:
        filtered.sort(key=lambda item: (-(item.get("fit_score") if item.get("fit_score") is not None else -1), item.get("program", "")))
    total = len(filtered)
    start = (page - 1) * page_size
    return {"items": filtered[start:start + page_size], "total": total, "page": page, "page_size": page_size}


def materialize_for_owner(db: Session, owner: str, row: PublicOpportunity) -> Job:
    """Materialize one explicitly selected shared posting into this owner's workspace."""
    record = _tracking(db, owner, row.id, create=True)
    if record.materialized_job_id is not None:
        existing = dashboard.get_job(db, owner, record.materialized_job_id)
        if existing is not None:
            return existing
        record.materialized_job_id = None
    value = _public_input(row, record.details or {})
    job, _ = dashboard.save(db, owner, value, provenance={"kind": "shared_public_catalog", "public_opportunity_id": row.id})
    job.opportunity_type = "research" if (row.category or "").casefold() == "research" else "job"
    record.materialized_job_id = job.id
    record.updated_at = datetime.now(timezone.utc)
    db.flush()
    return job


def get_for_owner(db: Session, owner: str, encoded_id: int) -> tuple[PublicOpportunity, PublicOpportunityTracking | None] | None:
    row = db.get(PublicOpportunity, -encoded_id) if encoded_id < 0 else None
    if row is None:
        return None
    return row, _tracking(db, owner, row.id)


def find_public_duplicate(db: Session, value: OpportunityInput) -> PublicOpportunity | None:
    identity = dashboard.canonical_url(value.official_url)
    if not identity:
        return None
    rows = db.execute(select(PublicOpportunity.id, PublicOpportunity.official_url)).all()
    matching_id = next((row_id for row_id, url in rows if dashboard.canonical_url(url) == identity), None)
    return db.get(PublicOpportunity, matching_id) if matching_id is not None else None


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
    job = materialize_for_owner(db, owner, row)
    if job is None:
        raise RuntimeError("The user's application job could not be loaded")
    job.status = "applied"
    record.details = (record.details or {}) | {"status": "Applied"}
    record.updated_at = datetime.now(timezone.utc)
    dashboard.sync_application(db, job, owner, "Applied")
    db.flush()
    return project_for_owner(db, owner, row, record)
