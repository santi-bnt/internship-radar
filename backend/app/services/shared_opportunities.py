"""Project shared catalog rows into the existing per-user Opportunities API."""
from __future__ import annotations

import hashlib
import logging
import re
import time
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from dataclasses import dataclass
from functools import lru_cache

from sqlalchemy import String, and_, case, func, inspect, or_, select, text
from sqlalchemy.orm import Session

from app.models import (
    Application,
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
    MAX_ATTEMPTS,
    opportunity_version,
    profile_version,
    profile_ready_for_evaluation,
    private_opportunity_version,
)

OVERLAY_FIELDS = frozenset({
    "notes", "status", "priority", "favorite", "compatibility_notes",
    "international_eligibility", "eligibility_notes", "funding", "funding_notes",
    "recommendation_letters", "recommendation_notes", "undergraduate_eligible",
    "citizenship_restriction", "host_required", "required_documents", "deadline_notes",
    "research_areas", "lab", "professor",
})

logger = logging.getLogger("internship_radar.scoring")
MAX_OPEN_EVIDENCE_AGE = timedelta(days=30)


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
    normalized_country = _sql_fold(func.trim(PublicOpportunity.country))
    normalized_location = _sql_fold(PublicOpportunity.location)
    guadalajara_fallback = and_(
        normalized_country.in_(("", "unknown", "unspecified")),
        or_(normalized_location.like("%, mexico%"), *(_metro_location_predicates(normalized_location))),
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
    if selected.get("metro_area") == "Guadalajara ZMG":
        statement = statement.where(or_(*_metro_location_predicates(normalized_location)))
    category = selected.get("program_type", "")
    if category == "Research Internship":
        statement = statement.where(func.lower(PublicOpportunity.category) == "research")
    elif category == "Industry Internship":
        statement = statement.where(func.lower(PublicOpportunity.category).not_in(("research", "ai_fellowship")))
    elif category == "Fellowship":
        statement = statement.where(func.lower(PublicOpportunity.category) == "ai_fellowship")
    return statement


def _metro_location_predicates(normalized_location):
    # Explicit ZMG municipalities only. A generic mention of Jalisco does not
    # imply Guadalajara, which avoids classifying Puerto Vallarta as metro.
    return tuple(normalized_location.like(f"%{name}%") for name in (
        "guadalajara", "zapopan", "tlaquepaque", "tonala", "tlajomulco", "el salto",
    ))


def _sql_fold(value):
    """Fold common Latin accents in SQL without database-specific extensions."""
    folded = func.lower(value)
    accents = {
        "a": ("c3a1", "c381"), "e": ("c3a9", "c389"),
        "i": ("c3ad", "c38d"), "o": ("c3b3", "c393"),
        "u": ("c3ba", "c39a", "c3bc", "c39c"), "n": ("c3b1", "c391"),
    }
    for target, encoded_values in accents.items():
        for encoded in encoded_values:
            folded = func.replace(folded, bytes.fromhex(encoded).decode("utf-8"), target)
    return folded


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


def _evidence_is_current(checked_at, now: datetime | None = None) -> bool:
    if checked_at is None:
        return False
    moment = now or datetime.now(timezone.utc)
    if checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=timezone.utc)
    return checked_at >= moment - MAX_OPEN_EVIDENCE_AGE


def _remote_type(location: str) -> str:
    normalized = _normalize_search(location)
    if "hybrid" in normalized:
        return "Hybrid"
    if "remote" in normalized or "worldwide" in normalized:
        return "Remote"
    if any(term in normalized for term in ("on-site", "onsite", "in person", "in-person")):
        return "On-site"
    return "Unknown"


def _target_company_matches(company: str, target_group: str) -> bool:
    from app.services.target_companies import ALIASES, HIGH_PRIORITY, TARGET_COMPANY_SEED

    normalized_company = _normalize_search(company)
    if not normalized_company:
        return False
    if target_group == "Oracle":
        names = {"Oracle", *ALIASES.get("Oracle", [])}
        normalized_names = {_normalize_search(name) for name in names}
        return any(normalized_company == name or normalized_company.startswith(f"{name} ") for name in normalized_names)
    selected_names = set().union(*TARGET_COMPANY_SEED.values()) if target_group in {"Target companies", "Other companies"} else set(TARGET_COMPANY_SEED.get(target_group, []))
    normalized_selected = {_normalize_search(name) for name in selected_names}
    for canonical, aliases in ALIASES.items():
        if _normalize_search(canonical) in normalized_selected:
            normalized_selected.update(_normalize_search(name) for name in aliases)
    if target_group == "Target companies":
        normalized_selected.update(_normalize_search(name) for name in HIGH_PRIORITY)
        return any(normalized_company == name or normalized_company.startswith(f"{name} ") for name in normalized_selected)
    if target_group == "Other companies":
        normalized_targets = normalized_selected | {_normalize_search(name) for name in HIGH_PRIORITY}
        return not any(normalized_company == name or normalized_company.startswith(f"{name} ") for name in normalized_targets)
    return any(normalized_company == name or normalized_company.startswith(f"{name} ") for name in normalized_selected)


def _date_matches(value, date_filter: str, now: datetime | None = None) -> bool:
    days = {"Last 24 hours": 1, "Last 3 days": 3, "Last 7 days": 7, "Last 14 days": 14, "Last 30 days": 30}.get(date_filter)
    if days is None or value is None:
        return days is None
    moment = now or datetime.now(timezone.utc)
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return False
    if hasattr(value, "tzinfo") and value.tzinfo is None:
        value = datetime.combine(value, datetime.min.time(), tzinfo=timezone.utc) if not isinstance(value, datetime) else value.replace(tzinfo=timezone.utc)
    return value >= moment - timedelta(days=days)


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
            "id", "owner_user_id", "public_opportunity_id", "job_id", "profile_version", "opportunity_version",
            "algorithm_version", "score", "eligibility_status", "recommendation", "result", "evaluated_at", "valid_until",
        },
        "public_opportunity_evaluation_jobs": {
            "id", "owner_user_id", "public_opportunity_id", "job_id", "profile_version", "opportunity_version",
            "algorithm_version", "status", "attempts", "available_at", "lease_until", "last_error_code", "created_at", "updated_at",
        },
    }
    expected_indexes = {
        "public_opportunity_evaluations": {"ix_public_evaluation_owner_score", "ix_public_evaluation_owner_eligibility", "ix_private_evaluation_owner_score"},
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
        if foreign_keys != {
            ("public_opportunity_id",): "public_opportunities",
            ("job_id", "owner_user_id"): "jobs",
        }:
            raise RuntimeError(f"Unexpected foreign key in {table}")
        unique = {tuple(item["column_names"]) for item in inspector.get_unique_constraints(table)}
        if not {
            ("owner_user_id", "public_opportunity_id"),
            ("owner_user_id", "job_id"),
        }.issubset(unique):
            raise RuntimeError(f"Rows in {table} are not uniquely owner-scoped")
        indexes = {item["name"] for item in inspector.get_indexes(table)}
        if not expected_indexes[table].issubset(indexes):
            raise RuntimeError(f"Persistent evaluation indexes are incomplete in {table}")
    job_unique = {tuple(item["column_names"]) for item in inspector.get_unique_constraints("jobs")}
    if ("id", "owner_user_id") not in job_unique:
        raise RuntimeError("Private evaluation owner foreign key is not enforceable")
    evaluation_checks = {item["name"] for item in inspector.get_check_constraints("public_opportunity_evaluations")}
    if evaluation_checks != {
        "ck_opportunity_evaluation_one_target", "ck_opportunity_evaluation_score_range",
    }:
        raise RuntimeError("Evaluation target exclusivity check is missing or unexpected")
    job_checks = {item["name"] for item in inspector.get_check_constraints("public_opportunity_evaluation_jobs")}
    if job_checks != {
        "ck_public_evaluation_job_status", "ck_public_evaluation_job_attempts_nonnegative",
        "ck_opportunity_evaluation_job_one_target",
    }:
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
    if country == "Unknown" and re.search(r"(?i)(guadalajara|jalisco|,\s*mexico\b)", _normalize_search(row.location or "")):
        country = "Mexico"
    category = (row.category or "job").casefold()
    program_type = "Research Internship" if category == "research" else "Fellowship" if category == "ai_fellowship" else "Industry Internship"
    normalized_status = (row.status or "unknown").casefold()
    status = {"open": "Open", "closed": "Closed", "active": "Open", "expired": "Closed"}.get(normalized_status, "Unknown")
    if status == "Open" and not _evidence_is_current(row.evidence_checked_at):
        status = "Unknown"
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
        official_status=(row.status or "unknown").casefold() if _evidence_is_current(row.evidence_checked_at) else "unknown",
        verification_status="verified" if _evidence_is_current(row.evidence_checked_at) and row.status in {"open", "closed", "active", "expired"} else "unverified",
        verification_method="public_catalog",
        verified_from_source=row.evidence_source or "",
        source_url=row.evidence_url or row.official_url,
        last_verified_at=row.evidence_checked_at,
        is_active=row.status in {"open", "active"} and _evidence_is_current(row.evidence_checked_at),
        status="active" if row.status in {"open", "active"} and _evidence_is_current(row.evidence_checked_at) else "saved",
        first_seen_at=row.imported_at,
        last_checked_at=row.evidence_checked_at,
        official_posted_at=posted_at,
        expires_at=expires_at,
        research_areas=[],
    )
    record_scoring_stage("job_materialization", (time.perf_counter() - materialize_started) * 1000)
    return _evaluate_job(job, profile, resume)


def _private_job_evaluation(job: Job, profile: UserProfile | None, resume: ResumeProfile | None) -> dict:
    """Evaluate an owner-private posting with the same scorer as catalog rows."""
    if profile is None:
        return {
            "score": None, "eligibility_status": "UNKNOWN", "recommendation": "Review profile",
            "reasons": ["Complete a profile to calculate a personal match."],
            "matched_skills": [], "missing_required_skills": [],
        }
    return _evaluate_job(job, profile, resume)


def _evaluate_job(job: Job, profile: UserProfile, resume: ResumeProfile | None) -> dict:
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
    status_text = {
        "failed": ("Evaluation failed", "The personalized evaluation exhausted its controlled retries."),
        "profile_incomplete": ("Complete your profile to calculate a match", "No score is shown until your profile has enough education and capability evidence."),
        "pending": ("Evaluation pending", "The durable scoring workflow will pick up this opportunity."),
        "processing": ("Evaluation in progress", "The durable scoring workflow is evaluating this opportunity."),
    }.get(calculation_status, ("Evaluation queued", "A personalized evaluation is queued for background processing."))
    evaluation = evaluation or {
        "score": None,
        "eligibility_status": "UNKNOWN",
        "recommendation": status_text[0],
        "reasons": [status_text[1]],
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
    tracked_application_status = str(details.get("application_status") or details.get("status") or "")
    value["application_status"] = tracked_application_status if tracked_application_status.casefold() in {
        "saved", "applied", "submitted", "interview", "rejected", "accepted", "offer",
    } else None
    value["current_publication_status"] = (
        "Open" if row.status.casefold() in {"open", "active"} and row.evidence_source and _evidence_is_current(row.evidence_checked_at)
        else "Closed" if row.status.casefold() in {"closed", "expired"}
        else "Unknown"
    )
    value["current_publication_checked_at"] = row.evidence_checked_at
    value["priority_reasons"] = _priority_reasons(value, row=row)
    return value


def _evaluation_status(
    profile: UserProfile | None,
    resume: ResumeProfile | None,
    job: PublicOpportunityEvaluationJob | None,
    evaluation: dict | None,
) -> str:
    if evaluation is not None:
        return "ready"
    if not profile_ready_for_evaluation(profile, resume):
        return "profile_incomplete"
    if job is None:
        return "pending"
    if job.status == "failed" and job.attempts >= 5:
        return "failed"
    return "processing" if job.status == "processing" else "queued"


@lru_cache(maxsize=1)
def _priority_target_company_names() -> frozenset[str]:
    from app.services.target_companies import ALIASES, HIGH_PRIORITY, TARGET_COMPANY_SEED
    names = set(HIGH_PRIORITY)
    names.update(*TARGET_COMPANY_SEED.values())
    for canonical, aliases in ALIASES.items():
        if canonical in names:
            names.update(aliases)
    return frozenset(names)


def _priority_order_key(item: dict) -> tuple[int, float, int, int, int, int, int, int, str]:
    """Rank current personalized scores first; manual priority is a tie-breaker."""
    evaluation = item.get("profile_evaluation") or {}
    eligibility = evaluation.get("eligibility_status") or (item.get("analysis") or {}).get("eligibility_status")
    score = evaluation.get("score")
    score_is_current = bool(evaluation) and score is not None and evaluation.get("calculation_status", "ready") == "ready"
    eligibility_rank = {"ELIGIBLE": 4, "LIKELY_ELIGIBLE": 3, "UNKNOWN": 2, "LIKELY_INELIGIBLE": 1}.get(eligibility, 0)
    deadline = _priority_deadline(item)
    days = (deadline - datetime.now(timezone.utc).date()).days if deadline else None
    urgency_rank = 3 if days is not None and 0 <= days <= 3 else 2 if days is not None and 0 <= days <= 7 else 1 if days is not None and 0 <= days <= 14 else 0
    personal_priority = str(item.get("priority") or "").casefold()
    explicitly_prioritized = bool(item.get("is_priority_pinned")) or personal_priority in {"very high", "high"}
    personal_rank = {"very high": 4, "high": 3, "medium": 2, "low": 1}.get(personal_priority, 0)
    company = str(item.get("organization") or item.get("company") or "")
    target_rank = int(company in _priority_target_company_names())
    checked = (item.get("provenance") or {}).get("verified_on") or item.get("last_verified_at")
    publication_status = item.get("current_publication_status") or item.get("official_status") or item.get("status")
    try:
        checked_at = datetime.fromisoformat(str(checked).replace("Z", "+00:00"))
        if checked_at.tzinfo is None:
            checked_at = checked_at.replace(tzinfo=timezone.utc)
        freshness_rank = int(datetime.now(timezone.utc) - checked_at <= MAX_OPEN_EVIDENCE_AGE and str(publication_status or "").casefold() in {"open", "active"})
    except (TypeError, ValueError):
        freshness_rank = 0
    posted = item.get("posted_at") or item.get("official_posted_at") or item.get("created_at")
    try:
        posted_at = datetime.fromisoformat(str(posted).replace("Z", "+00:00"))
        if posted_at.tzinfo is None:
            posted_at = posted_at.replace(tzinfo=timezone.utc)
        recent_rank = int(datetime.now(timezone.utc) - posted_at <= timedelta(days=14))
    except (TypeError, ValueError):
        recent_rank = 0
    return (
        -int(score_is_current), -(float(score) if score_is_current else 0.0),
        -eligibility_rank, -urgency_rank, -int(explicitly_prioritized), -personal_rank,
        -target_rank, -(freshness_rank + recent_rank), str(item.get("program", "")).casefold(),
    )


def _priority_deadline(item: dict) -> date | None:
    value = item.get("deadline") or item.get("deadline_at") or item.get("application_deadline")
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except (TypeError, ValueError):
        return None


def _private_priority_exclusion(item: dict, today: date | None = None) -> str | None:
    publication_status = str(item.get("current_publication_status") or item.get("official_status") or "").casefold()
    if publication_status in {"closed", "expired"}:
        return "publication_closed"
    application_status = str(item.get("application_status") or item.get("status") or "").casefold()
    if application_status in {"applied", "submitted", "interview", "rejected", "accepted", "offer"}:
        return "already_applied"
    deadline = _priority_deadline(item)
    if deadline is not None and deadline < (today or datetime.now(timezone.utc).date()):
        return "deadline_expired"
    evaluation = item.get("profile_evaluation") or {}
    eligibility = evaluation.get("eligibility_status") or (item.get("analysis") or {}).get("eligibility_status")
    if eligibility == "NOT_ELIGIBLE":
        return "confirmed_ineligible"
    score = evaluation.get("score")
    score_is_current = bool(evaluation) and score is not None and evaluation.get("calculation_status", "ready") == "ready"
    priority = str(item.get("priority") or "").casefold()
    if not score_is_current and not item.get("is_priority_pinned") and priority not in {"high", "very high"}:
        return "evaluation_pending"
    return None


def _private_publication_projection(item: dict) -> tuple[str, object | None]:
    """Project a private Job's official status without trusting personal state."""
    status = str(item.get("official_status") or "").casefold()
    if status in {"closed", "expired"}:
        return "Closed", item.get("last_verified_at")
    checked = item.get("last_verified_at") or (item.get("provenance") or {}).get("verified_on")
    if isinstance(checked, str):
        try:
            checked = datetime.fromisoformat(checked.replace("Z", "+00:00"))
        except ValueError:
            checked = None
    evidence_source = item.get("verified_from_source") or (item.get("provenance") or {}).get("kind")
    if status in {"open", "active"} and evidence_source and _evidence_is_current(checked):
        return "Open", checked
    return "Unknown", checked


def _priority_reasons(item: dict, *, row: PublicOpportunity | None = None) -> list[str]:
    evaluation = item.get("profile_evaluation") or {}
    eligibility = evaluation.get("eligibility_status") or (item.get("analysis") or {}).get("eligibility_status")
    reasons: list[str] = []
    if eligibility == "ELIGIBLE":
        reasons.append("Eligibility confirmed")
    elif eligibility == "LIKELY_ELIGIBLE":
        reasons.append("Likely eligible")
    elif eligibility == "UNKNOWN" or not eligibility:
        reasons.append("Eligibility unknown; review requirements")
    elif eligibility == "LIKELY_INELIGIBLE":
        reasons.append("Eligibility may not be met; review requirements")
    score = evaluation.get("score")
    if score is None:
        calculation_status = evaluation.get("calculation_status")
        reasons.append(
            "Score pending; evaluation failed"
            if calculation_status == "failed"
            else "Score pending; evaluation queued"
            if calculation_status in {"queued", "processing", "pending"}
            else "Profile incomplete; evaluation is intentionally not queued"
            if calculation_status == "profile_incomplete"
            else "Score unavailable; review before prioritizing"
        )
    if score is not None and score >= 85:
        reasons.append("Strong current profile match")
    elif score is not None and score >= 70:
        reasons.append("Good current profile match")
    company = str(item.get("organization") or item.get("company") or "")
    if company in _priority_target_company_names() or item.get("is_target_company"):
        reasons.append("Target company")
    personal_priority = str(item.get("priority") or "").casefold()
    if personal_priority in {"very high", "high"}:
        reasons.insert(0, f"Marked {personal_priority} priority by you")
    deadline_value = row.deadline if row is not None else item.get("deadline") or item.get("deadline_at") or item.get("application_deadline")
    try:
        deadline = deadline_value if hasattr(deadline_value, "year") else datetime.fromisoformat(str(deadline_value).replace("Z", "+00:00")).date()
        if hasattr(deadline, "date"):
            deadline = deadline.date()
        days = (deadline - datetime.now(timezone.utc).date()).days
        if 0 <= days <= 7:
            reasons.append("Deadline within 7 days")
        elif 0 <= days <= 14:
            reasons.append("Deadline within 14 days")
    except (TypeError, ValueError):
        pass
    checked = row.evidence_checked_at if row is not None else (item.get("provenance") or {}).get("verified_on") or item.get("last_verified_at")
    try:
        checked_at = checked if isinstance(checked, datetime) else datetime.fromisoformat(str(checked).replace("Z", "+00:00"))
        if checked_at.tzinfo is None:
            checked_at = checked_at.replace(tzinfo=timezone.utc)
        evidence_source = row.evidence_source if row is not None else (item.get("provenance") or {}).get("kind")
        publication_status = row.status if row is not None else item.get("current_publication_status") or item.get("official_status")
        if (
            str(publication_status or "").casefold() in {"open", "active"}
            and evidence_source
            and datetime.now(timezone.utc) - checked_at <= MAX_OPEN_EVIDENCE_AGE
        ):
            reasons.append("Recent official verification")
        else:
            reasons.append("Publication status unknown or verification stale")
    except (TypeError, ValueError):
        reasons.append("Publication status unknown or verification stale")
    if item.get("is_priority_pinned"):
        reasons.insert(0, "Pinned by you")
    if str(item.get("application_status") or item.get("status") or "").casefold() == "applied":
        reasons.append("Already applied")
    return reasons[:4] or ["Current evaluation needs review"]


def _align_private_scores_with_catalog(
    db: Session,
    owner: str,
    private: list[dict],
    expected_profile_version: str,
) -> list[dict]:
    """Use the current durable catalog evaluation for a materialized duplicate.

    Private Job snapshots may retain a score calculated by the legacy JobAnalysis
    path. When their canonical URL is also in the shared catalog, that score is
    not authoritative: both views must show the owner/profile/version-scoped
    evaluation from migration 43. Missing or stale evaluations are visibly
    pending instead of falling back to an old score.
    """
    private_by_url: dict[str, list[dict]] = {}
    for item in private:
        url = str(item.get("official_url") or "").strip()
        if url:
            private_by_url.setdefault(dashboard.canonical_url(url), []).append(item)
    if not private_by_url:
        return _align_private_unique_evaluations(db, owner, private, expected_profile_version)

    public_rows = db.execute(select(
        PublicOpportunity.id, PublicOpportunity.official_url, PublicOpportunity.payload_hash,
        PublicOpportunity.status, PublicOpportunity.evidence_checked_at, PublicOpportunity.evidence_source,
    )).all()
    matched: dict[int, tuple[str, str, str, object, str]] = {}
    public_id_by_url: dict[str, int] = {}
    for public_id, official_url, payload_hash, status, evidence_checked_at, evidence_source in public_rows:
        canonical = dashboard.canonical_url(official_url)
        if canonical in private_by_url:
            matched[public_id] = (payload_hash, canonical, status, evidence_checked_at, evidence_source)
            public_id_by_url[canonical] = public_id
    if not matched:
        return _align_private_unique_evaluations(db, owner, private, expected_profile_version)

    now = datetime.now(timezone.utc)
    evaluations = {
        item.public_opportunity_id: item
        for item in db.scalars(select(PublicOpportunityEvaluation).where(
            PublicOpportunityEvaluation.owner_user_id == owner,
            PublicOpportunityEvaluation.public_opportunity_id.in_(matched),
            PublicOpportunityEvaluation.profile_version == expected_profile_version,
            PublicOpportunityEvaluation.algorithm_version == ALGORITHM_VERSION,
            or_(PublicOpportunityEvaluation.valid_until.is_(None), PublicOpportunityEvaluation.valid_until > now),
        ))
    }
    aligned = []
    for item in private:
        canonical = dashboard.canonical_url(str(item.get("official_url") or ""))
        public_id = public_id_by_url.get(canonical)
        if public_id is None:
            aligned.append(item)
            continue
        evaluation = evaluations.get(public_id)
        payload_hash, _, public_status, checked_at, evidence_source = matched[public_id]
        if evaluation is None or evaluation.opportunity_version != payload_hash:
            evaluation_view = {
                "score": None,
                "eligibility_status": "UNKNOWN",
                "recommendation": "Evaluation queued",
                "reasons": ["The current profile and posting versions are awaiting durable evaluation."],
                "matched_skills": [],
                "missing_required_skills": [],
                "calculation_status": "queued",
            }
        else:
            evaluation_view = dict(evaluation.result or {})
            evaluation_view.update(
                score=evaluation.score,
                eligibility_status=evaluation.eligibility_status,
                recommendation=evaluation.recommendation,
                calculation_status="ready",
            )
        score = evaluation_view["score"]
        value = {
            **item,
            "fit_score": score,
            "fit_reasons": evaluation_view["reasons"],
            "compatibility_level": "Unknown" if score is None else "Strong" if score >= 75 else "Partial" if score >= 50 else "Low",
            "profile_evaluation": evaluation_view,
            "current_publication_status": (
                "Open" if public_status in {"open", "active"} and evidence_source and _evidence_is_current(checked_at)
                else "Closed" if public_status in {"closed", "expired"}
                else "Unknown"
            ),
            "current_publication_checked_at": checked_at,
        }
        if value.get("status") == "Open" and public_status in {"open", "active"} and not (evidence_source and _evidence_is_current(checked_at)):
            value["status"] = "Unknown"
        aligned.append(value)
    return _align_private_unique_evaluations(db, owner, aligned, expected_profile_version)


def _align_private_unique_evaluations(
    db: Session,
    owner: str,
    items: list[dict],
    expected_profile_version: str,
) -> list[dict]:
    """Project current durable scores for private jobs with no public twin."""
    private_ids = {int(item["id"]) for item in items if isinstance(item.get("id"), int) and item["id"] > 0}
    if not private_ids:
        return items
    now = datetime.now(timezone.utc)
    profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
    resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
    jobs = {
        job.id: job
        for job in db.scalars(select(Job).where(Job.owner_user_id == owner, Job.id.in_(private_ids)))
    }
    if not jobs:
        return items
    evaluations = {
        evaluation.job_id: evaluation
        for evaluation in db.scalars(select(PublicOpportunityEvaluation).where(
            PublicOpportunityEvaluation.owner_user_id == owner,
            PublicOpportunityEvaluation.job_id.in_(jobs),
            PublicOpportunityEvaluation.profile_version == expected_profile_version,
            PublicOpportunityEvaluation.algorithm_version == ALGORITHM_VERSION,
            or_(PublicOpportunityEvaluation.valid_until.is_(None), PublicOpportunityEvaluation.valid_until > now),
        ))
    }
    queue = {
        work.job_id: work
        for work in db.scalars(select(PublicOpportunityEvaluationJob).where(
            PublicOpportunityEvaluationJob.owner_user_id == owner,
            PublicOpportunityEvaluationJob.job_id.in_(jobs),
        ))
    }
    ready = profile_ready_for_evaluation(profile, resume)
    aligned = []
    for item in items:
        job_id = item.get("id")
        job = jobs.get(job_id) if isinstance(job_id, int) else None
        if job is None or "current_publication_status" in item:
            aligned.append(item)
            continue
        version = private_opportunity_version(job)
        evaluation = evaluations.get(job_id)
        if ready and evaluation is not None and evaluation.opportunity_version == version:
            evaluation_view = dict(evaluation.result or {})
            evaluation_view.update(
                score=evaluation.score,
                eligibility_status=evaluation.eligibility_status,
                recommendation=evaluation.recommendation,
                calculation_status="ready",
                evaluated_at=evaluation.evaluated_at.isoformat(),
                valid_until=evaluation.valid_until.isoformat() if evaluation.valid_until else None,
            )
        else:
            work = queue.get(job_id)
            if not ready:
                calculation_status = "profile_incomplete"
            elif work and work.profile_version == expected_profile_version and work.opportunity_version == version and work.status == "processing":
                calculation_status = "processing"
            elif work and work.profile_version == expected_profile_version and work.opportunity_version == version and work.status == "failed" and work.attempts >= MAX_ATTEMPTS:
                calculation_status = "failed"
            else:
                calculation_status = "pending"
            label, reason = {
                "profile_incomplete": ("Complete your profile to calculate a match", "No score is shown until your profile has enough education and capability evidence."),
                "processing": ("Evaluation in progress", "The durable scoring workflow is evaluating this private opportunity."),
                "failed": ("Evaluation failed", "The private evaluation exhausted its controlled retries."),
                "pending": ("Evaluation pending", "The durable scoring workflow will pick up this private opportunity."),
            }[calculation_status]
            evaluation_view = {
                "score": None, "eligibility_status": "UNKNOWN", "recommendation": label,
                "reasons": [reason], "matched_skills": [], "missing_required_skills": [],
                "calculation_status": calculation_status,
            }
        score = evaluation_view["score"]
        aligned.append({
            **item,
            "fit_score": score,
            "fit_reasons": evaluation_view["reasons"],
            "compatibility_level": "Unknown" if score is None else "Strong" if score >= 75 else "Partial" if score >= 50 else "Low",
            "profile_evaluation": evaluation_view,
        })
    return aligned


def current_profile_evaluations_for_jobs(db: Session, owner: str, jobs: list[Job]) -> dict[int, dict]:
    """Return current owner-scoped public or private evaluations for owned jobs.

    This is a response overlay only: it never updates the private JobAnalysis
    snapshot or copies a private job into the shared catalog.
    """
    if not jobs:
        return {}
    owned_jobs = list(db.scalars(select(Job).where(
        Job.owner_user_id == owner,
        Job.id.in_([job.id for job in jobs if job.id is not None]),
    )))
    if not owned_jobs:
        return {}
    profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
    resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
    expected_profile = profile_version(profile, resume)
    snapshots = [{
        "id": job.id,
        "official_url": job.canonical_official_url or job.research_url or job.apply_url or job.source_url,
        "status": job.official_status,
    } for job in owned_jobs]
    aligned = _align_private_scores_with_catalog(db, owner, snapshots, expected_profile)
    return {
        int(item["id"]): {
            "evaluation": item.get("profile_evaluation"),
            "fit_score": item.get("fit_score"),
            "fit_reasons": item.get("fit_reasons", []),
            "publication_status": item.get("current_publication_status", "Unknown"),
            "publication_checked_at": item.get("current_publication_checked_at"),
        }
        for item in aligned
    }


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
    existing_jobs = _align_private_scores_with_catalog(db, owner, existing_jobs, expected_profile_version)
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
            calculation_status = _evaluation_status(profile, resume, job, evaluation)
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
    return _project_for_owner(db, owner, existing_jobs)[0]


def _country_group(value: str, location: str = "") -> str:
    normalized = re.sub(r"\s+", " ", _normalize_search(value)).strip()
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
        if _GUADALAJARA_METRO.search(location) or re.search(r",\s*mexico\b", _normalize_search(location)):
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
    private = _align_private_scores_with_catalog(db, owner, private, expected_profile)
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
             or_(PublicOpportunity.location.ilike("%, mexico%"), metro)),
    )
    folded_zmg_country = _sql_fold(func.trim(PublicOpportunity.country))
    mexico_or_unknown_fallback = or_(mexico_or_unknown_fallback, folded_zmg_country.in_(("mexico", "mx")))
    zmg = db.scalar(select(func.count(PublicOpportunity.id)).where(
        PublicOpportunity.id.not_in(duplicate_ids) if duplicate_ids else True,
        mexico_or_unknown_fallback, metro,
    )) or 0
    zmg += sum(
        1 for item in private
        if _country_group(str(item.get("country") or ""), str(item.get("location") or "")) == "Mexico"
        and _GUADALAJARA_METRO.search(f"{item.get('city', '')} {item.get('location', '')}")
    )
    evidence_cutoff = datetime.now(timezone.utc) - MAX_OPEN_EVIDENCE_AGE
    verified_open = db.scalar(select(func.count(PublicOpportunity.id)).where(
        PublicOpportunity.id.not_in(duplicate_ids) if duplicate_ids else True,
        func.lower(PublicOpportunity.status).in_(("open", "active")),
        PublicOpportunity.evidence_checked_at >= evidence_cutoff, PublicOpportunity.evidence_source != "",
    )) or 0
    known_status = func.lower(PublicOpportunity.status).in_(("open", "active", "closed", "expired"))
    unknown_status = db.scalar(select(func.count(PublicOpportunity.id)).where(
        PublicOpportunity.id.not_in(duplicate_ids) if duplicate_ids else True,
        or_(~known_status, PublicOpportunity.evidence_checked_at.is_(None),
            PublicOpportunity.evidence_checked_at < evidence_cutoff, PublicOpportunity.evidence_source == ""),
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
    public_recent_rows = db.scalars(base.order_by(PublicOpportunity.imported_at.desc(), PublicOpportunity.id.desc()).limit(6)).all()
    current_scores = db.scalar(
        select(func.count(PublicOpportunityEvaluation.id))
        .join(PublicOpportunity, PublicOpportunity.id == PublicOpportunityEvaluation.public_opportunity_id)
        .where(valid_evaluation, PublicOpportunity.id.not_in(duplicate_ids) if duplicate_ids else True)
    ) or 0
    failed_jobs = db.scalar(select(func.count(PublicOpportunityEvaluationJob.id)).where(
        PublicOpportunityEvaluationJob.owner_user_id == owner,
        PublicOpportunityEvaluationJob.public_opportunity_id.is_not(None),
        PublicOpportunityEvaluationJob.status == "failed",
        PublicOpportunityEvaluationJob.attempts >= 5,
        PublicOpportunityEvaluationJob.public_opportunity_id.not_in(duplicate_ids) if duplicate_ids else True,
    )) or 0
    queue_counts = dict(db.execute(select(
        PublicOpportunityEvaluationJob.status, func.count(PublicOpportunityEvaluationJob.id),
    ).where(
        PublicOpportunityEvaluationJob.owner_user_id == owner,
        PublicOpportunityEvaluationJob.public_opportunity_id.is_not(None),
        PublicOpportunityEvaluationJob.public_opportunity_id.not_in(duplicate_ids) if duplicate_ids else True,
    ).group_by(PublicOpportunityEvaluationJob.status)).all())

    def summary_item(row: PublicOpportunity, evaluation: PublicOpportunityEvaluation | None = None) -> dict:
        country = row.country or "Unknown"
        if country == "Unknown" and re.search(r"(?i)(guadalajara|jalisco|,\s*mexico\b)", _normalize_search(row.location or "")):
            country = "Mexico"
        status = {"open": "Open", "closed": "Closed", "active": "Open", "expired": "Closed"}.get((row.status or "unknown").casefold(), "Unknown")
        if status == "Open" and not _evidence_is_current(row.evidence_checked_at):
            status = "Unknown"
        return {
            "id": -row.id, "program": row.title, "organization": row.company, "country": country,
            "city": _city(row.location or "", country),
            "program_type": "Research Internship" if row.category == "research" else "Fellowship" if row.category == "ai_fellowship" else "Industry Internship",
            "status": status, "fit_score": evaluation.score if evaluation else None,
            "eligibility_status": evaluation.eligibility_status if evaluation else "UNKNOWN",
            "official_url": row.official_url, "created_at": _timestamp(row.imported_at),
        }

    def summary_item_from_projection(item: dict) -> dict:
        evaluation = item.get("profile_evaluation") or {}
        return {
            "id": item["id"],
            "program": item.get("program", ""),
            "organization": item.get("organization", ""),
            "country": item.get("country") or "Unknown",
            "city": item.get("city") or "Unknown",
            "program_type": item.get("program_type") or "Unknown",
            "status": item.get("status") or "Unknown",
            "fit_score": item.get("fit_score"),
            "eligibility_status": evaluation.get("eligibility_status", "UNKNOWN"),
            "official_url": item.get("official_url", ""),
        }

    ranked = page_for_owner(db, owner, existing_jobs=private, page=1, page_size=6, align_private=False)["items"]
    best = [summary_item_from_projection(item) for item in ranked]
    recent = sorted([*private, *(summary_item(row) for row in public_recent_rows)], key=lambda item: str(item.get("created_at") or ""), reverse=True)[:6]
    for item in private:
        countries[_country_group(str(item.get("country") or ""), str(item.get("location") or ""))] += 1
        kind = str(item.get("program_type") or "").casefold()
        category_totals["Research" if "research" in kind else "Industry" if kind else "Other"] += 1
    logger.info(
        "scoring_stages operation=dashboard_catalog_summary public=%s current_evaluations=%s queued=%s duration_ms=%.1f",
        shared_count, current_scores, queue_counts.get("queued", 0), (time.perf_counter() - started) * 1000,
    )
    return {
        "total_unique": len(private) + shared_count,
        "private_unique": len(private), "shared_unique": shared_count,
        "by_country": dict(countries), "by_category": dict(category_totals),
        "guadalajara_zmg": zmg, "public_verified_open": verified_open,
        "public_unknown_status_or_evidence": unknown_status, "favorites": favorite_count,
        "recommendations_status": "ready" if current_scores == shared_count else "failed" if failed_jobs else "calculating",
        "evaluation_queue": {
            "ready": current_scores,
            "pending": max(0, shared_count - current_scores),
            "queued": queue_counts.get("queued", 0),
            "processing": queue_counts.get("processing", 0),
            "failed": failed_jobs,
        },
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
    align_private: bool = True,
) -> dict:
    """Filter and page persisted scores; HTTP requests never enqueue catalog work."""
    selected = filters or {}
    private = existing_jobs if existing_jobs is not None else dashboard.list_opportunities(db, owner)
    profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
    resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
    expected_profile = profile_version(profile, resume)
    if align_private:
        private = _align_private_scores_with_catalog(db, owner, private, expected_profile)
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
            elif key == "metro_area":
                matches = expected != "Guadalajara ZMG" or bool(_GUADALAJARA_METRO.search(f"{item.get('city', '')} {item.get('location', '')}"))
            elif key == "favorite":
                matches = bool(item.get("favorite"))
            elif key == "profile_eligibility":
                matches = (item.get("profile_evaluation") or {}).get("eligibility_status") == expected
            elif key == "recommendation":
                matches = (item.get("profile_evaluation") or {}).get("recommendation") == expected
            elif key == "min_score":
                score = item.get("fit_score")
                matches = score is not None and score >= float(expected)
            elif key == "remote_type":
                actual = item.get("remote_type") or _remote_type(str(item.get("location") or item.get("city") or ""))
                matches = actual == expected
            elif key == "date":
                matches = _date_matches(item.get("official_posted_at") or item.get("created_at"), expected)
            elif key == "target_group":
                matches = _target_company_matches(str(item.get("organization") or ""), expected)
            else:
                actual = item.get(key)
                matches = expected in actual if isinstance(actual, list) else actual == expected
            if not matches:
                break
        if matches:
            if sort == "Priority" and _private_priority_exclusion(item) is not None:
                continue
            private_row = {**item}
            private_row["current_publication_status"], private_row["current_publication_checked_at"] = _private_publication_projection(item)
            private_row["priority_reasons"] = _priority_reasons(private_row)
            private_filtered.append(private_row)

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
        if key == "favorite":
            detail = PublicOpportunityTracking.details["favorite"]
            statement = statement.where(detail.as_boolean().is_(True))
        elif key == "profile_eligibility":
            statement = statement.where(PublicOpportunityEvaluation.eligibility_status == expected)
        elif key == "recommendation":
            statement = statement.where(PublicOpportunityEvaluation.recommendation == expected)
        elif key == "min_score":
            statement = statement.where(PublicOpportunityEvaluation.score >= float(expected))
        elif key == "remote_type":
            normalized_location = _sql_fold(PublicOpportunity.location)
            remote_patterns = {
                "Remote": ("%remote%", "%worldwide%"),
                "Hybrid": ("%hybrid%",),
                "On-site": ("%on-site%", "%onsite%", "%in person%", "%in-person%"),
            }.get(expected, ())
            statement = statement.where(or_(*(normalized_location.like(pattern) for pattern in remote_patterns)))
        elif key == "metro_area":
            continue  # already applied by the portable SQL predicate above
        elif key == "date":
            days = {"Last 24 hours": 1, "Last 3 days": 3, "Last 7 days": 7, "Last 14 days": 14, "Last 30 days": 30}.get(expected)
            if days:
                cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).date()
                statement = statement.where(func.coalesce(PublicOpportunity.posted_date, func.date(PublicOpportunity.imported_at)) >= cutoff)
        elif key == "target_group":
            from app.services.target_companies import ALIASES, HIGH_PRIORITY, TARGET_COMPANY_SEED
            target_names = set(HIGH_PRIORITY)
            if expected in TARGET_COMPANY_SEED:
                target_names = set(TARGET_COMPANY_SEED[expected])
            elif expected == "Oracle":
                target_names = {"Oracle", *ALIASES.get("Oracle", [])}
            elif expected == "Other companies":
                target_names = set().union(*TARGET_COMPANY_SEED.values(), HIGH_PRIORITY)
                if target_names:
                    for canonical, aliases in ALIASES.items():
                        if canonical in target_names:
                            target_names.update(aliases)
                    statement = statement.where(PublicOpportunity.company.not_in(target_names))
                continue
            for canonical, aliases in ALIASES.items():
                if canonical in target_names:
                    target_names.update(aliases)
            statement = statement.where(PublicOpportunity.company.in_(target_names))
        elif key in {"research_areas", "funding"}:
            detail = PublicOpportunityTracking.details[key]
            statement = statement.where(func.cast(detail, String).ilike(f'%"{expected}"%'))
        elif key == "status":
            detail = PublicOpportunityTracking.details["status"]
            public_status = case(
                (and_(func.lower(PublicOpportunity.status).in_(("open", "active")), PublicOpportunity.evidence_checked_at >= datetime.now(timezone.utc) - MAX_OPEN_EVIDENCE_AGE, PublicOpportunity.evidence_source != ""), "Open"),
                (func.lower(PublicOpportunity.status).in_(("closed", "expired")), "Closed"),
                else_="Unknown",
            )
            statement = statement.where(func.coalesce(detail.as_string(), public_status) == expected)
        else:
            detail = PublicOpportunityTracking.details[key]
            statement = statement.where(detail.as_string() == expected)

    if sort == "Priority":
        today = datetime.now(timezone.utc).date()
        applied_tracking_status = func.lower(func.coalesce(PublicOpportunityTracking.details["status"].as_string(), ""))
        applied_application = select(Application.id).where(
            Application.owner_user_id == owner,
            Application.job_id == PublicOpportunityTracking.materialized_job_id,
            func.lower(Application.status).in_(("applied", "submitted", "interview", "rejected", "accepted", "offer")),
        ).exists()
        personal_pin = PublicOpportunityTracking.details["is_priority_pinned"].as_boolean()
        normalized_priority = func.lower(func.coalesce(PublicOpportunityTracking.details["priority"].as_string(), "Medium"))
        statement = statement.where(
            ~func.lower(func.trim(PublicOpportunity.status)).in_(("closed", "expired")),
            or_(PublicOpportunity.deadline.is_(None), PublicOpportunity.deadline >= today),
            or_(
                PublicOpportunityEvaluation.id.is_(None),
                func.upper(PublicOpportunityEvaluation.eligibility_status) != "NOT_ELIGIBLE",
            ),
            ~applied_tracking_status.in_(("applied", "submitted", "interview", "rejected", "accepted", "offer")),
            or_(PublicOpportunityTracking.materialized_job_id.is_(None), ~applied_application),
            or_(
                PublicOpportunityEvaluation.score.is_not(None),
                personal_pin.is_(True), normalized_priority.in_(("high", "very high")),
            ),
        )

    count_statement = select(func.count()).select_from(statement.with_only_columns(PublicOpportunity.id).order_by(None).subquery())
    public_total = db.scalar(count_statement) or 0
    priority_value = func.coalesce(PublicOpportunityTracking.details["priority"].as_string(), "Medium")
    if sort == "Deadline":
        statement = statement.order_by(PublicOpportunity.deadline.is_(None), PublicOpportunity.deadline.asc(), PublicOpportunity.title.asc())
    elif sort == "Priority":
        eligibility_rank = case(
            (PublicOpportunityEvaluation.eligibility_status == "ELIGIBLE", 4),
            (PublicOpportunityEvaluation.eligibility_status == "LIKELY_ELIGIBLE", 3),
            (PublicOpportunityEvaluation.eligibility_status == "UNKNOWN", 2),
            (PublicOpportunityEvaluation.eligibility_status == "LIKELY_INELIGIBLE", 1), else_=0,
        )
        deadline_rank = case(
            (and_(PublicOpportunity.deadline.is_not(None), PublicOpportunity.deadline >= today, PublicOpportunity.deadline <= today + timedelta(days=3)), 3),
            (and_(PublicOpportunity.deadline.is_not(None), PublicOpportunity.deadline > today + timedelta(days=3), PublicOpportunity.deadline <= today + timedelta(days=7)), 2),
            (and_(PublicOpportunity.deadline.is_not(None), PublicOpportunity.deadline > today + timedelta(days=7), PublicOpportunity.deadline <= today + timedelta(days=14)), 1), else_=0,
        )
        target_rank = case((PublicOpportunity.company.in_(_priority_target_company_names()), 2), else_=0)
        freshness_rank = case(
            (and_(PublicOpportunity.status.in_(("open", "active")), PublicOpportunity.evidence_source != "", PublicOpportunity.evidence_checked_at >= datetime.now(timezone.utc) - MAX_OPEN_EVIDENCE_AGE), 2),
            (func.coalesce(PublicOpportunity.posted_date, func.date(PublicOpportunity.imported_at)) >= (datetime.now(timezone.utc) - timedelta(days=14)).date(), 1), else_=0,
        )
        normalized_priority = func.lower(priority_value)
        personal_priority_rank = case(
            (normalized_priority == "very high", 4), (normalized_priority == "high", 3),
            (normalized_priority == "medium", 2), (normalized_priority == "low", 1), else_=0,
        )
        personal_pin = PublicOpportunityTracking.details["is_priority_pinned"].as_boolean()
        explicitly_prioritized = case(
            (or_(personal_pin.is_(True), normalized_priority.in_(("very high", "high"))), 1), else_=0,
        )
        has_current_score = case((PublicOpportunityEvaluation.score.is_not(None), 1), else_=0)
        posted_recently = case((func.coalesce(PublicOpportunity.posted_date, func.date(PublicOpportunity.imported_at)) >= (today - timedelta(days=14)), 1), else_=0)
        statement = statement.order_by(
            has_current_score.desc(),
            PublicOpportunityEvaluation.score.desc().nulls_last(),
            eligibility_rank.desc(), deadline_rank.desc(), explicitly_prioritized.desc(), personal_priority_rank.desc(),
            target_rank.desc(), (freshness_rank + posted_recently).desc(), PublicOpportunity.title.asc(),
        )
    elif sort == "Recently Added":
        statement = statement.order_by(PublicOpportunity.imported_at.desc(), PublicOpportunity.title.asc())
    elif sort == "Recently Updated":
        statement = statement.order_by(func.coalesce(PublicOpportunityTracking.updated_at, PublicOpportunity.imported_at).desc(), PublicOpportunity.title.asc())
    elif sort == "Country":
        statement = statement.order_by(PublicOpportunity.country.asc(), PublicOpportunity.title.asc())
    elif sort == "University":
        statement = statement.order_by(PublicOpportunity.company.asc(), PublicOpportunity.title.asc())
    elif sort == "Lowest Match":
        statement = statement.order_by(PublicOpportunityEvaluation.score.asc().nulls_last(), PublicOpportunity.title.asc())
    else:
        statement = statement.order_by(PublicOpportunityEvaluation.score.desc().nulls_last(), PublicOpportunity.title.asc())

    start = (page - 1) * page_size
    candidate_limit = start + page_size + len(private_filtered)
    rows = db.execute(statement.limit(candidate_limit)).all()
    public_items = []
    for row, tracking, evaluation_row, job_row in rows:
        evaluation = evaluation_row.result if evaluation_row is not None else None
        calculation_status = _evaluation_status(profile, resume, job_row, evaluation)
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
        combined.sort(key=_priority_order_key)
    elif sort == "Recently Added":
        combined.sort(key=lambda item: (-timestamp(item, "created_at"), item.get("program", "")))
    elif sort == "Recently Updated":
        combined.sort(key=lambda item: (-timestamp(item, "updated_at"), item.get("program", "")))
    elif sort == "Country":
        combined.sort(key=lambda item: (str(item.get("country") or "").casefold(), item.get("program", "")))
    elif sort == "University":
        combined.sort(key=lambda item: (str(item.get("organization") or "").casefold(), item.get("program", "")))
    elif sort == "Lowest Match":
        combined.sort(key=lambda item: (item.get("fit_score") if item.get("fit_score") is not None else float("inf"), item.get("program", "")))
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
    status = _evaluation_status(profile, resume, job, evaluation.result if evaluation is not None else None)
    return _as_dashboard_row(row, record, evaluation.result if evaluation is not None else None, status)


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
