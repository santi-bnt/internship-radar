"""Project shared catalog rows into the existing per-user Opportunities API."""
from __future__ import annotations

import hashlib
import logging
import re
import time
import unicodedata
from collections import Counter
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass

from sqlalchemy import String, and_, case, func, inspect, or_, select, text
from sqlalchemy.orm import Session

from app.models import (
    Job,
    PublicOpportunity,
    PublicOpportunityEvaluation,
    PublicOpportunityEvaluationJob,
    PublicOpportunityTracking,
    ResumeProfile,
    UserProfile,
)
from app.schemas.opportunities import OpportunityInput
from app.services import opportunity_dashboard as dashboard
from app.services.memory_metrics import record_scoring_stage, scoring_stage_scope
from app.services.normalization import scoped_clean_text_cache
from app.services.scoring import analyze_job
from app.services.public_opportunity_evaluations import (
    ALGORITHM_VERSION,
    enqueue_owner_evaluations,
    opportunity_version,
    profile_version,
)

OVERLAY_FIELDS = frozenset({
    "notes", "status", "priority", "favorite", "compatibility_notes",
    "international_eligibility", "eligibility_notes", "funding", "funding_notes",
    "recommendation_letters", "recommendation_notes", "undergraduate_eligible",
    "citizenship_restriction", "host_required", "required_documents", "deadline_notes",
    "research_areas", "lab", "professor",
})

logger = logging.getLogger("internship_radar.scoring")


@dataclass(slots=True)
class _CatalogProjection:
    """Only public fields used by projection/scoring; avoids ORM identity-map rows."""
    id: int
    company: str
    title: str
    description: str
    location: str
    country: str
    category: str
    official_url: str
    deadline: object
    status: str
    evidence_source: str
    evidence_url: str
    evidence_checked_at: object
    payload_hash: str
    imported_at: object


@dataclass(slots=True)
class _TrackingProjection:
    details: dict
    updated_at: object
    materialized_job_id: int | None


def _catalog_projection_query():
    return select(
        PublicOpportunity.id,
        PublicOpportunity.company,
        PublicOpportunity.title,
        PublicOpportunity.description,
        PublicOpportunity.location,
        PublicOpportunity.country,
        PublicOpportunity.category,
        PublicOpportunity.official_url,
        PublicOpportunity.deadline,
        PublicOpportunity.status,
        PublicOpportunity.evidence_source,
        PublicOpportunity.evidence_url,
        PublicOpportunity.evidence_checked_at,
        PublicOpportunity.payload_hash,
        PublicOpportunity.imported_at,
    ).order_by(PublicOpportunity.id)


def _catalog_projection(values) -> _CatalogProjection:
    return _CatalogProjection(*values)


def _public_filter_statement(filters: dict[str, str] | None):
    statement = _catalog_projection_query()
    selected = filters or {}
    country = selected.get("country", "")
    normalized_country = func.lower(func.trim(PublicOpportunity.country))
    guadalajara_fallback = and_(
        normalized_country.in_(("", "unknown", "unspecified")),
        or_(
            func.lower(PublicOpportunity.location).like("%guadalajara%"),
            func.lower(PublicOpportunity.location).like("%jalisco%"),
            func.lower(PublicOpportunity.location).like("%, mexico%"),
        ),
    )
    unknown_without_fallback = and_(
        normalized_country.in_(("", "unknown", "unspecified")),
        ~or_(
            func.lower(PublicOpportunity.location).like("%guadalajara%"),
            func.lower(PublicOpportunity.location).like("%jalisco%"),
            func.lower(PublicOpportunity.location).like("%, mexico%"),
        ),
    )
    if country == "Mexico":
        statement = statement.where(or_(normalized_country.in_(("mexico", "méxico", "mx")), guadalajara_fallback))
    elif country == "United States":
        statement = statement.where(normalized_country.in_(("united states", "united states of america", "usa", "us", "u.s.", "u.s.a.")))
    elif country == "Canada":
        statement = statement.where(normalized_country.in_(("canada", "ca")))
    elif country == "Europe":
        statement = statement.where(normalized_country.in_(tuple(sorted(_EUROPE_COUNTRIES))))
    elif country == "Other":
        known_groups = (
            "mexico", "méxico", "mx", "united states", "united states of america", "usa", "us", "u.s.", "u.s.a.",
            "canada", "ca", *sorted(_EUROPE_COUNTRIES),
        )
        statement = statement.where(~normalized_country.in_(known_groups), ~guadalajara_fallback)
    category = selected.get("program_type", "")
    if category == "Research Internship":
        statement = statement.where(func.lower(PublicOpportunity.category) == "research")
    elif category == "Industry Internship":
        statement = statement.where(func.lower(PublicOpportunity.category).not_in(("research", "ai_fellowship")))
    elif category == "Fellowship":
        statement = statement.where(func.lower(PublicOpportunity.category) == "ai_fellowship")
    return statement


def _public_search_statement(db: Session, owner: str, query: str):
    """Return a safe SQL superset for ASCII searches over public catalog fields.

    Python applies the canonical accent-insensitive search after projection. On
    PostgreSQL, include every row with non-ASCII searchable text as a fallback,
    so SQL narrowing cannot hide a match such as ``Mexico`` in ``México``.
    Owner tracking rows remain eligible only when their owner-scoped overlay
    actually contains the current search term.
    """
    terms = [term for term in _normalize_search(query).split() if term]
    if not terms or db.bind is None:
        return None
    dialect = db.bind.dialect.name
    if dialect == "sqlite" and all(term.isascii() for term in terms):
        searchable = (
            PublicOpportunity.title, PublicOpportunity.company, PublicOpportunity.country,
            PublicOpportunity.location, PublicOpportunity.description,
        )
        predicates = []
        for term in terms:
            escaped = term.replace("%", "\\%").replace("_", "\\_")
            tracked_ids = select(PublicOpportunityTracking.public_opportunity_id).where(
                PublicOpportunityTracking.owner_user_id == owner,
                func.cast(PublicOpportunityTracking.details, String).ilike(f"%{escaped}%", escape="\\"),
            )
            predicates.append(or_(
                *(func.lower(column).like(f"%{escaped}%", escape="\\") for column in searchable),
                PublicOpportunity.id.in_(tracked_ids),
            ))
        return and_(*predicates)
    if any(not term.isascii() for term in terms) or dialect != "postgresql":
        return None

    searchable = (
        PublicOpportunity.title,
        PublicOpportunity.company,
        PublicOpportunity.country,
        PublicOpportunity.location,
        PublicOpportunity.description,
    )
    non_ascii = or_(*(func.octet_length(column) > func.char_length(column) for column in searchable))
    statement = None
    for term in terms:
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        tracked_ids = select(PublicOpportunityTracking.public_opportunity_id).where(
            PublicOpportunityTracking.owner_user_id == owner,
            func.cast(PublicOpportunityTracking.details, String).ilike(f"%{escaped}%", escape="\\"),
        )
        match = or_(*(column.ilike(f"%{escaped}%", escape="\\") for column in searchable))
        predicate = or_(match, non_ascii, PublicOpportunity.id.in_(tracked_ids))
        statement = predicate if statement is None else and_(statement, predicate)
    return statement


def _timestamp(value) -> str:
    return value.isoformat() if value is not None else ""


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


def validate_evaluation_schema(engine) -> dict[str, int | bool]:
    inspector = inspect(engine)
    expected = {
        "public_opportunity_evaluations": {
            "id", "owner_user_id", "public_opportunity_id", "profile_version", "opportunity_version",
            "algorithm_version", "score", "eligibility_status", "recommendation", "result", "evaluated_at", "valid_until",
        },
        "public_opportunity_evaluation_jobs": {
            "id", "owner_user_id", "public_opportunity_id", "profile_version", "opportunity_version",
            "algorithm_version", "status", "attempts", "available_at", "lease_until", "last_error_code", "created_at", "updated_at",
        },
    }
    expected_indexes = {
        "public_opportunity_evaluations": {"ix_public_evaluation_owner_score", "ix_public_evaluation_owner_eligibility"},
        "public_opportunity_evaluation_jobs": {"ix_public_evaluation_job_ready", "ix_public_evaluation_job_owner"},
    }
    tables = set(inspector.get_table_names())
    if not set(expected).issubset(tables):
        raise RuntimeError("Persistent public evaluation migration has not been applied")
    for table, columns_expected in expected.items():
        actual = {column["name"] for column in inspector.get_columns(table)}
        if actual != columns_expected:
            raise RuntimeError(f"Unexpected persistent evaluation columns in {table}")
        foreign_keys = {tuple(item["constrained_columns"]): item["referred_table"] for item in inspector.get_foreign_keys(table)}
        if foreign_keys != {("public_opportunity_id",): "public_opportunities"}:
            raise RuntimeError(f"Unexpected foreign key in {table}")
        unique = {tuple(item["column_names"]) for item in inspector.get_unique_constraints(table)}
        if ("owner_user_id", "public_opportunity_id") not in unique:
            raise RuntimeError(f"Rows in {table} are not uniquely owner-scoped")
        indexes = {item["name"] for item in inspector.get_indexes(table)}
        if not expected_indexes[table].issubset(indexes):
            raise RuntimeError(f"Persistent evaluation indexes are incomplete in {table}")
    job_checks = {item["name"] for item in inspector.get_check_constraints("public_opportunity_evaluation_jobs")}
    if job_checks != {"ck_public_evaluation_job_status", "ck_public_evaluation_job_attempts_nonnegative"}:
        raise RuntimeError("Persistent evaluation job checks are missing or unexpected")
    if engine.dialect.name == "postgresql":
        with engine.connect() as connection:
            for table in expected:
                privileges = connection.execute(text(
                    "SELECT has_table_privilege(current_user, :table_name, 'SELECT'), "
                    "has_table_privilege(current_user, :table_name, 'INSERT'), "
                    "has_table_privilege(current_user, :table_name, 'UPDATE')"
                ), {"table_name": f"public.{table}"}).one()
                if not all(privileges):
                    raise RuntimeError(f"Database role lacks required access to {table}")
    return {"tables": len(expected), "owner_scoped_unique": True, "profile_values_persisted": False}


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
    materialize_started = time.perf_counter()
    posted_at = None
    if row.posted_date:
        posted_at = datetime.combine(row.posted_date, datetime.min.time(), tzinfo=timezone.utc)
    expires_at = None
    if row.deadline:
        expires_at = datetime.combine(row.deadline + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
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
        official_posted_at=posted_at,
        expires_at=expires_at,
        research_areas=[],
    )
    record_scoring_stage("job_materialization", (time.perf_counter() - materialize_started) * 1000)
    with scoped_clean_text_cache():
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


def _as_dashboard_row(
    row: PublicOpportunity,
    record: PublicOpportunityTracking | None,
    evaluation: dict | None = None,
    calculation_status: str = "queued",
) -> dict:
    details = record.details or {} if record else {}
    materialize_started = time.perf_counter()
    value = _public_input(row, details).model_dump(mode="json")
    record_scoring_stage("response_materialization", (time.perf_counter() - materialize_started) * 1000)
    evaluation = evaluation or {
        "score": None,
        "eligibility_status": "UNKNOWN",
        "recommendation": "Evaluation failed" if calculation_status == "failed" else "Evaluation queued",
        "reasons": ["The personalized evaluation exhausted its controlled retries." if calculation_status == "failed" else "A personalized evaluation is queued for background processing."],
        "matched_skills": [],
        "missing_required_skills": [],
        "calculation_status": calculation_status,
    }
    if "calculation_status" not in evaluation:
        evaluation = {**evaluation, "calculation_status": "ready"}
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


def _project_for_owner(
    db: Session,
    owner: str,
    existing_jobs: list[dict],
    filters: dict[str, str] | None = None,
    query: str = "",
) -> tuple[list[dict], list[_CatalogProjection]]:
    projection_started = time.perf_counter()
    scoring_count = 0
    profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
    resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
    expected_profile_version = profile_version(profile, resume)
    now = datetime.now(timezone.utc)
    evaluations = {
        item.public_opportunity_id: item
        for item in db.scalars(select(PublicOpportunityEvaluation).where(
            PublicOpportunityEvaluation.owner_user_id == owner,
            PublicOpportunityEvaluation.profile_version == expected_profile_version,
            PublicOpportunityEvaluation.algorithm_version == ALGORITHM_VERSION,
            or_(PublicOpportunityEvaluation.valid_until.is_(None), PublicOpportunityEvaluation.valid_until > now),
        ))
    }
    records = db.execute(select(
        PublicOpportunityTracking.public_opportunity_id,
        PublicOpportunityTracking.details,
        PublicOpportunityTracking.updated_at,
        PublicOpportunityTracking.materialized_job_id,
    ).where(PublicOpportunityTracking.owner_user_id == owner))
    by_public_id = {
        public_id: _TrackingProjection(details or {}, updated_at, materialized_job_id)
        for public_id, details, updated_at, materialized_job_id in records
    }
    jobs_by_public_id = {
        job.public_opportunity_id: job
        for job in db.scalars(select(PublicOpportunityEvaluationJob).where(
            PublicOpportunityEvaluationJob.owner_user_id == owner
        ))
    }
    private_urls = {
        dashboard.canonical_url(str(item.get("official_url") or ""))
        for item in existing_jobs
        if item.get("official_url")
    }
    shared = []
    visible_rows = []
    statement = _public_filter_statement(filters)
    search_predicate = _public_search_statement(db, owner, query)
    if search_predicate is not None:
        statement = statement.where(search_predicate)
    with scoring_stage_scope("owner_projection"):
        for row_values in db.execute(statement).yield_per(256):
            row = _catalog_projection(row_values)
            dedup_started = time.perf_counter()
            is_duplicate = dashboard.canonical_url(row.official_url) in private_urls
            record_scoring_stage("deduplication", (time.perf_counter() - dedup_started) * 1000)
            if is_duplicate:
                continue
            visible_rows.append(row)
            record = by_public_id.get(row.id)
            persisted = evaluations.get(row.id)
            evaluation = persisted.result if persisted is not None and persisted.opportunity_version == row.payload_hash else None
            job = jobs_by_public_id.get(row.id)
            calculation_status = "failed" if job is not None and job.status == "failed" and job.attempts >= 5 else "queued"
            shared.append(_as_dashboard_row(row, record, evaluation, calculation_status))
            scoring_count += persisted is not None
    logger.info(
        "scoring_stages operation=owner_projection candidates=%d persisted_evaluations=%d request_scoring_ms=0 total_ms=%.1f",
        len(visible_rows),
        scoring_count,
        (time.perf_counter() - projection_started) * 1000,
    )
    return existing_jobs + shared, visible_rows


def list_for_owner(db: Session, owner: str, existing_jobs: list[dict]) -> list[dict]:
    enqueue_owner_evaluations(db, owner)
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
    """Return SQL aggregates plus persisted recommendations without scoring work."""
    private = existing_jobs if existing_jobs is not None else dashboard.list_opportunities(db, owner)
    started = time.perf_counter()
    profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
    resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
    expected_profile = profile_version(profile, resume)
    queued = enqueue_owner_evaluations(db, owner)
    private_urls = {
        dashboard.canonical_url(str(item.get("official_url") or ""))
        for item in private if item.get("official_url")
    }
    public_urls = db.execute(select(PublicOpportunity.id, PublicOpportunity.official_url)).all()
    duplicate_ids = [row_id for row_id, url in public_urls if dashboard.canonical_url(url) in private_urls]
    base = select(PublicOpportunity).where(
        PublicOpportunity.id.not_in(duplicate_ids) if duplicate_ids else True
    )
    shared_count = db.scalar(select(func.count()).select_from(base.subquery())) or 0

    countries: Counter[str] = Counter()
    for country, location, count in db.execute(
        select(PublicOpportunity.country, PublicOpportunity.location, func.count(PublicOpportunity.id))
        .where(PublicOpportunity.id.not_in(duplicate_ids) if duplicate_ids else True)
        .group_by(PublicOpportunity.country, PublicOpportunity.location)
    ):
        countries[_country_group(country or "Unknown", location or "")] += count
    categories = Counter(dict(db.execute(
        select(PublicOpportunity.category, func.count(PublicOpportunity.id))
        .where(PublicOpportunity.id.not_in(duplicate_ids) if duplicate_ids else True)
        .group_by(PublicOpportunity.category)
    ).all()))
    category_totals = Counter()
    for category, count in categories.items():
        category_totals["Research" if (category or "").casefold() == "research" else "Industry"] += count
    zmg_terms = ("%guadalajara%", "%zapopan%", "%tlaquepaque%", "%tonala%", "%tonalá%", "%tlajomulco%", "%el salto%")
    metro = or_(*(PublicOpportunity.location.ilike(term) for term in zmg_terms))
    mexico_or_unknown_fallback = or_(
        func.lower(func.trim(PublicOpportunity.country)).in_(("mexico", "mÃ©xico", "mx")),
        and_(func.lower(func.trim(PublicOpportunity.country)).in_(("", "unknown", "unspecified")),
             or_(PublicOpportunity.location.ilike("%jalisco%"), PublicOpportunity.location.ilike("%, mexico%"), metro)),
    )
    zmg = db.scalar(select(func.count(PublicOpportunity.id)).where(
        PublicOpportunity.id.not_in(duplicate_ids) if duplicate_ids else True,
        mexico_or_unknown_fallback, metro,
    )) or 0
    verified_open = db.scalar(select(func.count(PublicOpportunity.id)).where(
        PublicOpportunity.id.not_in(duplicate_ids) if duplicate_ids else True,
        func.lower(PublicOpportunity.status).in_(("open", "active")),
        PublicOpportunity.evidence_checked_at.is_not(None), PublicOpportunity.evidence_source != "",
    )) or 0
    known_status = func.lower(PublicOpportunity.status).in_(("open", "active", "closed", "expired"))
    unknown_status = db.scalar(select(func.count(PublicOpportunity.id)).where(
        PublicOpportunity.id.not_in(duplicate_ids) if duplicate_ids else True,
        or_(~known_status, PublicOpportunity.evidence_checked_at.is_(None), PublicOpportunity.evidence_source == ""),
    )) or 0

    tracking_favorite = PublicOpportunityTracking.details["favorite"].as_boolean().is_(True)
    favorite_count = sum(bool(item.get("favorite")) for item in private) + (db.scalar(
        select(func.count(PublicOpportunityTracking.id)).where(
            PublicOpportunityTracking.owner_user_id == owner, tracking_favorite,
            PublicOpportunityTracking.public_opportunity_id.not_in(duplicate_ids) if duplicate_ids else True,
        )
    ) or 0)
    now = datetime.now(timezone.utc)
    valid_evaluation = and_(
        PublicOpportunityEvaluation.owner_user_id == owner,
        PublicOpportunityEvaluation.profile_version == expected_profile,
        PublicOpportunityEvaluation.algorithm_version == ALGORITHM_VERSION,
        PublicOpportunityEvaluation.opportunity_version == PublicOpportunity.payload_hash,
        or_(PublicOpportunityEvaluation.valid_until.is_(None), PublicOpportunityEvaluation.valid_until > now),
    )
    public_best_rows = db.execute(
        select(PublicOpportunity, PublicOpportunityEvaluation)
        .join(PublicOpportunityEvaluation, and_(
            PublicOpportunityEvaluation.public_opportunity_id == PublicOpportunity.id, valid_evaluation
        ))
        .where(PublicOpportunity.id.not_in(duplicate_ids) if duplicate_ids else True)
        .order_by(PublicOpportunityEvaluation.score.desc().nulls_last(), PublicOpportunity.title.asc())
        .limit(6)
    ).all()
    public_recent_rows = db.scalars(base.order_by(PublicOpportunity.imported_at.desc(), PublicOpportunity.id.desc()).limit(6)).all()
    current_scores = db.scalar(
        select(func.count(PublicOpportunityEvaluation.id))
        .join(PublicOpportunity, PublicOpportunity.id == PublicOpportunityEvaluation.public_opportunity_id)
        .where(valid_evaluation, PublicOpportunity.id.not_in(duplicate_ids) if duplicate_ids else True)
    ) or 0
    failed_jobs = db.scalar(select(func.count(PublicOpportunityEvaluationJob.id)).where(
        PublicOpportunityEvaluationJob.owner_user_id == owner,
        PublicOpportunityEvaluationJob.status == "failed",
        PublicOpportunityEvaluationJob.attempts >= 5,
        PublicOpportunityEvaluationJob.public_opportunity_id.not_in(duplicate_ids) if duplicate_ids else True,
    )) or 0

    def summary_item(row: PublicOpportunity, evaluation: PublicOpportunityEvaluation | None = None) -> dict:
        country = row.country or "Unknown"
        if country == "Unknown" and re.search(r"(?i)(guadalajara|jalisco|,\s*mexico\b)", row.location or ""):
            country = "Mexico"
        status = {"open": "Open", "closed": "Closed", "active": "Open", "expired": "Closed"}.get((row.status or "unknown").casefold(), "Unknown")
        return {
            "id": -row.id, "program": row.title, "organization": row.company, "country": country,
            "city": _city(row.location or "", country),
            "program_type": "Research Internship" if row.category == "research" else "Fellowship" if row.category == "ai_fellowship" else "Industry Internship",
            "status": status, "fit_score": evaluation.score if evaluation else None,
            "eligibility_status": evaluation.eligibility_status if evaluation else "UNKNOWN",
            "official_url": row.official_url, "created_at": _timestamp(row.imported_at),
        }

    private_best = sorted(private, key=lambda item: (item.get("fit_score") if item.get("fit_score") is not None else -1, str(item.get("program") or "")), reverse=True)[:6]
    public_best = [summary_item(row, evaluation) for row, evaluation in public_best_rows]
    best = sorted([*private_best, *public_best], key=lambda item: (item.get("fit_score") if item.get("fit_score") is not None else -1, str(item.get("program") or "")), reverse=True)[:6]
    recent = sorted([*private, *(summary_item(row) for row in public_recent_rows)], key=lambda item: str(item.get("created_at") or ""), reverse=True)[:6]
    for item in private:
        countries[_country_group(str(item.get("country") or ""), str(item.get("location") or ""))] += 1
        kind = str(item.get("program_type") or "").casefold()
        category_totals["Research" if "research" in kind else "Industry" if kind else "Other"] += 1
    logger.info(
        "scoring_stages operation=dashboard_catalog_summary public=%s current_evaluations=%s queued=%s duration_ms=%.1f",
        shared_count, current_scores, queued["queued"], (time.perf_counter() - started) * 1000,
    )
    return {
        "total_unique": len(private) + shared_count,
        "private_unique": len(private), "shared_unique": shared_count,
        "by_country": dict(countries), "by_category": dict(category_totals),
        "guadalajara_zmg": zmg, "public_verified_open": verified_open,
        "public_unknown_status_or_evidence": unknown_status, "favorites": favorite_count,
        "recommendations_status": "ready" if current_scores == shared_count else "failed" if failed_jobs else "calculating",
        "best_matches": best, "recent": recent,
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
    """Queue stale scoring durably, then filter/rank/page shared rows in SQL."""
    selected = filters or {}
    private = existing_jobs if existing_jobs is not None else dashboard.list_opportunities(db, owner)
    profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
    resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
    expected_profile = profile_version(profile, resume)
    enqueue_owner_evaluations(db, owner)

    normalize = _normalize_search
    terms = [term for term in normalize(query).strip().split() if term]
    private_filtered: list[dict] = []
    for item in private:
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
            private_filtered.append(item)

    private_urls = {
        dashboard.canonical_url(str(item.get("official_url") or ""))
        for item in private if item.get("official_url")
    }
    public_urls = db.execute(select(PublicOpportunity.id, PublicOpportunity.official_url)).all()
    duplicate_ids = [row_id for row_id, url in public_urls if dashboard.canonical_url(url) in private_urls]
    statement = select(PublicOpportunity, PublicOpportunityTracking, PublicOpportunityEvaluation, PublicOpportunityEvaluationJob).outerjoin(
        PublicOpportunityTracking,
        and_(PublicOpportunityTracking.public_opportunity_id == PublicOpportunity.id,
             PublicOpportunityTracking.owner_user_id == owner),
    ).outerjoin(
        PublicOpportunityEvaluation,
        and_(PublicOpportunityEvaluation.public_opportunity_id == PublicOpportunity.id,
             PublicOpportunityEvaluation.owner_user_id == owner,
             PublicOpportunityEvaluation.profile_version == expected_profile,
             PublicOpportunityEvaluation.algorithm_version == ALGORITHM_VERSION,
             PublicOpportunityEvaluation.opportunity_version == PublicOpportunity.payload_hash,
             or_(PublicOpportunityEvaluation.valid_until.is_(None), PublicOpportunityEvaluation.valid_until > datetime.now(timezone.utc))),
    ).outerjoin(
        PublicOpportunityEvaluationJob,
        and_(PublicOpportunityEvaluationJob.public_opportunity_id == PublicOpportunity.id,
             PublicOpportunityEvaluationJob.owner_user_id == owner),
    )
    for criteria in _public_filter_statement(selected)._where_criteria:
        statement = statement.where(criteria)
    if duplicate_ids:
        statement = statement.where(PublicOpportunity.id.not_in(duplicate_ids))
    search_predicate = _public_search_statement(db, owner, query)
    if search_predicate is not None:
        statement = statement.where(search_predicate)

    for key, expected in selected.items():
        if not expected or key in {"country", "program_type"}:
            continue
        detail = PublicOpportunityTracking.details[key]
        if key == "favorite":
            statement = statement.where(detail.as_boolean().is_(True))
        elif key == "profile_eligibility":
            statement = statement.where(PublicOpportunityEvaluation.eligibility_status == expected)
        elif key in {"research_areas", "funding"}:
            statement = statement.where(func.cast(detail, String).ilike(f'%"{expected}"%'))
        elif key == "status":
            public_status = case(
                (func.lower(PublicOpportunity.status).in_(("open", "active")), "Open"),
                (func.lower(PublicOpportunity.status).in_(("closed", "expired")), "Closed"),
                else_="Unknown",
            )
            statement = statement.where(func.coalesce(detail.as_string(), public_status) == expected)
        else:
            statement = statement.where(detail.as_string() == expected)

    count_statement = select(func.count()).select_from(statement.with_only_columns(PublicOpportunity.id).order_by(None).subquery())
    public_total = db.scalar(count_statement) or 0
    priority_value = func.coalesce(PublicOpportunityTracking.details["priority"].as_string(), "Medium")
    if sort == "Deadline":
        statement = statement.order_by(PublicOpportunity.deadline.is_(None), PublicOpportunity.deadline.asc(), PublicOpportunity.title.asc())
    elif sort == "Priority":
        priority_rank = case((priority_value == "Very High", 4), (priority_value == "High", 3), (priority_value == "Medium", 2), (priority_value == "Low", 1), else_=0)
        statement = statement.order_by(priority_rank.desc(), PublicOpportunity.title.asc())
    elif sort == "Recently Added":
        statement = statement.order_by(PublicOpportunity.imported_at.desc(), PublicOpportunity.title.asc())
    elif sort == "Recently Updated":
        statement = statement.order_by(func.coalesce(PublicOpportunityTracking.updated_at, PublicOpportunity.imported_at).desc(), PublicOpportunity.title.asc())
    elif sort == "Country":
        statement = statement.order_by(PublicOpportunity.country.asc(), PublicOpportunity.title.asc())
    elif sort == "University":
        statement = statement.order_by(PublicOpportunity.company.asc(), PublicOpportunity.title.asc())
    else:
        statement = statement.order_by(PublicOpportunityEvaluation.score.desc().nulls_last(), PublicOpportunity.title.asc())

    start = (page - 1) * page_size
    candidate_limit = start + page_size + len(private_filtered)
    rows = db.execute(statement.limit(candidate_limit)).all()
    public_items = []
    for row, tracking, evaluation_row, job_row in rows:
        evaluation = evaluation_row.result if evaluation_row is not None else None
        calculation_status = "failed" if evaluation is None and job_row is not None and job_row.status == "failed" and job_row.attempts >= 5 else "queued"
        public_items.append(_as_dashboard_row(row, tracking, evaluation, calculation_status))
    combined = [*private_filtered, *public_items]

    def timestamp(item: dict, field: str) -> float:
        value = item.get(field)
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if value else 0
        except (AttributeError, ValueError, OverflowError):
            return 0

    if sort == "Deadline":
        combined.sort(key=lambda item: (timestamp(item, "deadline_at") or timestamp(item, "deadline") or float("inf"), item.get("program", "")))
    elif sort == "Priority":
        priorities = ["Very High", "High", "Medium", "Low"]
        combined.sort(key=lambda item: (-(priorities.index(item.get("priority")) if item.get("priority") in priorities else -1), item.get("program", "")))
    elif sort == "Recently Added":
        combined.sort(key=lambda item: (-timestamp(item, "created_at"), item.get("program", "")))
    elif sort == "Recently Updated":
        combined.sort(key=lambda item: (-timestamp(item, "updated_at"), item.get("program", "")))
    elif sort == "Country":
        combined.sort(key=lambda item: (str(item.get("country") or "").casefold(), item.get("program", "")))
    elif sort == "University":
        combined.sort(key=lambda item: (str(item.get("organization") or "").casefold(), item.get("program", "")))
    else:
        combined.sort(key=lambda item: (-(item.get("fit_score") if item.get("fit_score") is not None else -1), item.get("program", "")))
    total = len(private_filtered) + public_total
    return {"items": combined[start:start + page_size], "total": total, "page": page, "page_size": page_size}


def _normalize_search(value: str) -> str:
    return "".join(
        character for character in unicodedata.normalize("NFD", str(value or ""))
        if unicodedata.category(character) != "Mn"
    ).casefold()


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
    enqueue_owner_evaluations(db, owner)
    profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
    resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
    expected_profile = profile_version(profile, resume)
    evaluation = db.scalar(select(PublicOpportunityEvaluation).where(
        PublicOpportunityEvaluation.owner_user_id == owner,
        PublicOpportunityEvaluation.public_opportunity_id == row.id,
        PublicOpportunityEvaluation.profile_version == expected_profile,
        PublicOpportunityEvaluation.opportunity_version == row.payload_hash,
        PublicOpportunityEvaluation.algorithm_version == ALGORITHM_VERSION,
        or_(PublicOpportunityEvaluation.valid_until.is_(None), PublicOpportunityEvaluation.valid_until > datetime.now(timezone.utc)),
    ))
    job = db.scalar(select(PublicOpportunityEvaluationJob).where(
        PublicOpportunityEvaluationJob.owner_user_id == owner,
        PublicOpportunityEvaluationJob.public_opportunity_id == row.id,
    ))
    failed = evaluation is None and job is not None and job.status == "failed" and job.attempts >= 5
    return _as_dashboard_row(row, record, evaluation.result if evaluation is not None else None, "failed" if failed else "queued")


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
