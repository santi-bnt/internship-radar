"""Durable, user-isolated scoring for the shared public opportunity catalog."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import logging

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.service_identity import AUTOMATION_SERVICE_USER_ID, is_automation_service_user
from app.models import (
    AuthorizedAccount,
    PublicOpportunity,
    PublicOpportunityEvaluation,
    PublicOpportunityEvaluationJob,
    ResumeProfile,
    UserProfile,
)

# v3 makes evaluation freshness/evidence age part of the durable input contract.
# Existing v2 rows must be re-enqueued instead of being presented as current.
ALGORITHM_VERSION = "public-score-v3"
MAX_ATTEMPTS = 5
LEASE_DURATION = timedelta(minutes=10)
logger = logging.getLogger("internship_radar.evaluation_jobs")

_PROFILE_FIELDS = (
    "degree", "graduation_year", "graduation_date", "degree_level_current", "degree_status",
    "expected_graduation_date", "degree_field", "veteran_status", "military_status",
    "military_spouse", "disability_status", "current_service_member", "work_authorizations",
    "work_authorized_countries", "us_work_authorized", "requires_us_employment_sponsorship",
    "skills", "projects",
)
_RESUME_FIELDS = (
    "skills_json", "projects_json", "coursework_json", "certifications_json",
    "experience_json", "github_evidence_json",
)


def _stable_hash(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=_json_default)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _json_default(value: object) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def profile_version(profile: UserProfile | None, resume: ResumeProfile | None) -> str:
    """Hash scoring inputs only; profile/resume values are never stored here."""
    values = {
        "profile": {name: getattr(profile, name, None) for name in _PROFILE_FIELDS} if profile else None,
        "resume": {name: getattr(resume, name, None) for name in _RESUME_FIELDS} if resume else None,
    }
    return _stable_hash(values)


def profile_ready_for_evaluation(profile: UserProfile | None, resume: ResumeProfile | None) -> bool:
    """Require substantive profile and capability evidence; never invent a score."""
    if profile is None or is_automation_service_user(profile.owner_user_id):
        return False
    if str(profile.onboarding_status or "").strip().upper() in {
        "INCOMPLETE", "PENDING", "NEEDS_INPUT", "NEEDS_COMPLETION", "DRAFT", "SERVICE_ACCOUNT",
    }:
        return False
    education_ready = _has_profile_evidence(profile.degree) and _has_profile_evidence(profile.university)
    capability_evidence = any(_has_profile_evidence(value) for value in (
        profile.skills,
        profile.projects,
        getattr(resume, "skills_json", None),
        getattr(resume, "projects_json", None),
        getattr(resume, "experience_json", None),
        getattr(resume, "coursework_json", None),
        getattr(resume, "certifications_json", None),
    ))
    return education_ready and capability_evidence


def _has_profile_evidence(value: object) -> bool:
    """Treat empty JSON and placeholder strings as missing profile evidence."""
    placeholders = {"", "unknown", "unspecified", "not applicable", "n/a", "none", "prefer not to say"}
    if value is None:
        return False
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in placeholders:
            return False
        try:
            decoded = json.loads(normalized)
        except (TypeError, ValueError):
            return True
        if decoded is value or isinstance(decoded, str) and decoded == value:
            return True
        return _has_profile_evidence(decoded)
    if isinstance(value, dict):
        return any(_has_profile_evidence(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_has_profile_evidence(item) for item in value)
    return bool(value)


def opportunity_version(row: PublicOpportunity) -> str:
    # payload_hash covers every allowlisted source field. imported_at is an
    # immutable ingestion timestamp for an upserted posting; its scoring effect
    # is represented by valid_until below.
    return row.payload_hash


def next_valid_until(row: PublicOpportunity, now: datetime) -> datetime | None:
    """Next instant at which analyze_job's time-dependent inputs can change."""
    boundaries: list[datetime] = []
    if row.imported_at:
        boundaries.append(row.imported_at + timedelta(days=7, microseconds=1))
    if row.evidence_checked_at:
        boundaries.append(row.evidence_checked_at + timedelta(days=1, microseconds=1))
    if row.posted_date:
        posted_at = datetime.combine(row.posted_date, time.min, tzinfo=timezone.utc)
        # _freshness groups posted age at <=7, <=21, <=45 and <=90 days.
        boundaries.extend(posted_at + timedelta(days=days, microseconds=1) for days in (8, 22, 46, 91))
    if row.deadline:
        deadline_end = datetime.combine(row.deadline + timedelta(days=1), time.min, tzinfo=timezone.utc)
        boundaries.append(deadline_end + timedelta(microseconds=1))
    future = [value for value in boundaries if _aware(value) > _aware(now)]
    return min(future) if future else None


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def enqueue_owner_evaluations(
    db: Session,
    owner: str,
    *,
    now: datetime | None = None,
    limit: int | None = None,
) -> dict[str, int]:
    """Coalesce stale evaluations into durable work, safe under concurrent requests."""
    if is_automation_service_user(owner):
        return {"stale": 0, "queued": 0}
    now = now or datetime.now(timezone.utc)
    profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
    resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
    if not profile_ready_for_evaluation(profile, resume):
        return {"stale": 0, "queued": 0}
    current_profile_version = profile_version(profile, resume)
    current_evaluation = and_(
        PublicOpportunityEvaluation.public_opportunity_id == PublicOpportunity.id,
        PublicOpportunityEvaluation.owner_user_id == owner,
        PublicOpportunityEvaluation.profile_version == current_profile_version,
        PublicOpportunityEvaluation.opportunity_version == PublicOpportunity.payload_hash,
        PublicOpportunityEvaluation.algorithm_version == ALGORITHM_VERSION,
        or_(PublicOpportunityEvaluation.valid_until.is_(None), PublicOpportunityEvaluation.valid_until > now),
    )
    statement = (
        select(PublicOpportunity)
        .outerjoin(PublicOpportunityEvaluation, current_evaluation)
        .where(PublicOpportunityEvaluation.id.is_(None))
        .order_by(PublicOpportunity.id)
    )
    if limit is not None:
        if limit < 1:
            raise ValueError("limit must be positive")
        statement = statement.limit(limit)
    rows = db.scalars(statement).all()
    if not rows:
        return {"stale": 0, "queued": 0}
    stale = [(row, opportunity_version(row)) for row in rows]
    if not stale:
        return {"stale": 0, "queued": 0}

    ids = [row.id for row, _version in stale]
    existing = {
        job.public_opportunity_id: job
        for job in db.scalars(select(PublicOpportunityEvaluationJob).where(
            PublicOpportunityEvaluationJob.owner_user_id == owner,
            PublicOpportunityEvaluationJob.public_opportunity_id.in_(ids),
        ).with_for_update())
    }
    missing_values = []
    queued = 0
    for row, current_opportunity_version in stale:
        job = existing.get(row.id)
        values = {
            "owner_user_id": owner,
            "public_opportunity_id": row.id,
            "profile_version": current_profile_version,
            "opportunity_version": current_opportunity_version,
            "algorithm_version": ALGORITHM_VERSION,
        }
        if job is None:
            missing_values.append(values | {
                "status": "queued", "attempts": 0, "available_at": now,
                "created_at": now, "updated_at": now,
            })
            queued += 1
            continue
        versions_changed = (
            job.profile_version != current_profile_version
            or job.opportunity_version != current_opportunity_version
            or job.algorithm_version != ALGORITHM_VERSION
        )
        expired_result = job.status == "completed"
        retry_due = job.status == "failed" and job.attempts < MAX_ATTEMPTS and _aware(job.available_at) <= _aware(now)
        if versions_changed or expired_result or retry_due:
            job.profile_version = current_profile_version
            job.opportunity_version = current_opportunity_version
            job.algorithm_version = ALGORITHM_VERSION
            job.status = "queued"
            job.available_at = now
            job.lease_until = None
            job.last_error_code = None
            if versions_changed:
                job.attempts = 0
            job.updated_at = now
            queued += 1

    if missing_values:
        dialect = db.bind.dialect.name if db.bind is not None else ""
        insert = pg_insert if dialect == "postgresql" else sqlite_insert if dialect == "sqlite" else None
        if insert is None:
            for values in missing_values:
                db.add(PublicOpportunityEvaluationJob(**values))
        else:
            for offset in range(0, len(missing_values), 250):
                statement = insert(PublicOpportunityEvaluationJob).values(missing_values[offset:offset + 250]).on_conflict_do_nothing(
                    index_elements=["owner_user_id", "public_opportunity_id"]
                )
                db.execute(statement)
    db.flush()
    return {"stale": len(stale), "queued": queued}


def enqueue_all_owners(
    db: Session,
    *,
    max_jobs: int = 500,
    now: datetime | None = None,
) -> dict[str, int]:
    """Queue an evenly budgeted, resumable slice for each ready human owner."""
    if max_jobs < 1:
        raise ValueError("max_jobs must be positive")
    now = now or datetime.now(timezone.utc)
    owners = set(db.scalars(select(UserProfile.owner_user_id).where(UserProfile.owner_user_id.is_not(None))))
    owners.update(db.scalars(select(ResumeProfile.user_id)))
    owners.update(db.scalars(select(AuthorizedAccount.user_id).where(AuthorizedAccount.is_active.is_(True))))
    owners = {owner for owner in owners if owner and not is_automation_service_user(owner)}
    ready_owners = []
    for owner in sorted(owners):
        profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
        resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
        if profile_ready_for_evaluation(profile, resume):
            ready_owners.append(owner)
    if not ready_owners:
        return {"owners": 0, "stale": 0, "queued": 0}
    if len(ready_owners) > max_jobs:
        # Rotate the bounded owner window by six-hour automation slot. Stable
        # ordering makes the cursor reproducible across runner restarts.
        slot = int(_aware(now).timestamp() // (6 * 60 * 60))
        start = (slot * max_jobs) % len(ready_owners)
        ready_owners = (ready_owners[start:] + ready_owners[:start])[:max_jobs]
    per_owner, remainder = divmod(max_jobs, len(ready_owners))
    if per_owner == 0:
        ready_owners = ready_owners[:max_jobs]
        per_owner = 1
        remainder = 0
    queued = stale = 0
    for index, owner in enumerate(ready_owners):
        owner_limit = per_owner + (1 if index < remainder else 0)
        result = enqueue_owner_evaluations(db, owner, limit=owner_limit)
        queued += result["queued"]
        stale += result["stale"]
    return {"owners": len(ready_owners), "stale": stale, "queued": queued}


def _claim_jobs(db: Session, *, batch_size: int, now: datetime) -> list[int]:
    ready = or_(
        (PublicOpportunityEvaluationJob.status == "queued") & (PublicOpportunityEvaluationJob.available_at <= now),
        (PublicOpportunityEvaluationJob.status == "failed") &
        (PublicOpportunityEvaluationJob.attempts < MAX_ATTEMPTS) & (PublicOpportunityEvaluationJob.available_at <= now),
        (PublicOpportunityEvaluationJob.status == "processing") & (PublicOpportunityEvaluationJob.lease_until <= now),
    )
    ranked_ready = select(
        PublicOpportunityEvaluationJob.id.label("job_id"),
        func.row_number().over(
            partition_by=PublicOpportunityEvaluationJob.owner_user_id,
            order_by=(PublicOpportunityEvaluationJob.available_at, PublicOpportunityEvaluationJob.id),
        ).label("owner_turn"),
    ).where(
        ready,
        PublicOpportunityEvaluationJob.owner_user_id != AUTOMATION_SERVICE_USER_ID,
    ).subquery()
    jobs = db.scalars(
        select(PublicOpportunityEvaluationJob)
        .join(ranked_ready, ranked_ready.c.job_id == PublicOpportunityEvaluationJob.id)
        .order_by(ranked_ready.c.owner_turn, PublicOpportunityEvaluationJob.available_at, PublicOpportunityEvaluationJob.id)
        .limit(batch_size)
        .with_for_update(of=PublicOpportunityEvaluationJob, skip_locked=True)
    ).all()
    ids = []
    for job in jobs:
        job.status = "processing"
        job.attempts += 1
        job.lease_until = now + LEASE_DURATION
        job.updated_at = now
        job.last_error_code = None
        ids.append(job.id)
    db.commit()
    return ids


def process_evaluation_batch(db: Session, *, batch_size: int = 100, now: datetime | None = None) -> dict[str, int]:
    """Claim and process durable work; expired leases are automatically reclaimed."""
    from app.services.shared_opportunities import _profile_evaluation

    if batch_size < 1 or batch_size > 1000:
        raise ValueError("batch_size must be between 1 and 1000")
    now = now or datetime.now(timezone.utc)
    job_ids = _claim_jobs(db, batch_size=batch_size, now=now)
    completed = retried = failed = 0
    for job_id in job_ids:
        try:
            job = db.get(PublicOpportunityEvaluationJob, job_id)
            if job is None or job.status != "processing":
                continue
            owner = job.owner_user_id
            public_id = job.public_opportunity_id
            profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
            resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
            row = db.get(PublicOpportunity, public_id)
            if row is None:
                job.status = "completed"
                job.lease_until = None
                db.commit()
                completed += 1
                continue
            current_profile_version = profile_version(profile, resume)
            current_opportunity_version = opportunity_version(row)
            if (
                current_profile_version != job.profile_version
                or current_opportunity_version != job.opportunity_version
                or job.algorithm_version != ALGORITHM_VERSION
            ):
                job.profile_version = current_profile_version
                job.opportunity_version = current_opportunity_version
                job.algorithm_version = ALGORITHM_VERSION
                job.status = "queued"
                job.available_at = now
                job.lease_until = None
                job.attempts = 0
                job.updated_at = now
                db.commit()
                retried += 1
                continue

            if not profile_ready_for_evaluation(profile, resume):
                # The owner may have removed or not yet completed profile
                # evidence since enqueue. A completed marker prevents retry
                # churn; a later profile version change reopens the job.
                job.status = "completed"
                job.lease_until = None
                job.last_error_code = None
                job.updated_at = now
                db.commit()
                completed += 1
                continue

            result = _profile_evaluation(row, profile, resume)
            evaluation = db.scalar(select(PublicOpportunityEvaluation).where(
                PublicOpportunityEvaluation.owner_user_id == owner,
                PublicOpportunityEvaluation.public_opportunity_id == public_id,
            ).with_for_update())
            if evaluation is None:
                evaluation = PublicOpportunityEvaluation(owner_user_id=owner, public_opportunity_id=public_id)
                db.add(evaluation)
            evaluation.profile_version = current_profile_version
            evaluation.opportunity_version = current_opportunity_version
            evaluation.algorithm_version = ALGORITHM_VERSION
            evaluation.score = result["score"]
            evaluation.eligibility_status = result["eligibility_status"]
            evaluation.recommendation = result["recommendation"]
            evaluation.result = {
                key: result[key] for key in (
                    "score", "eligibility_status", "recommendation", "reasons",
                    "matched_skills", "missing_required_skills",
                )
            }
            evaluation.evaluated_at = now
            evaluation.valid_until = next_valid_until(row, now)
            job.status = "completed"
            job.lease_until = None
            job.last_error_code = None
            job.updated_at = now
            db.commit()
            completed += 1
        except Exception as exc:
            db.rollback()
            job = db.get(PublicOpportunityEvaluationJob, job_id)
            if job is None:
                continue
            job.status = "failed"
            job.lease_until = None
            job.last_error_code = type(exc).__name__[:80]
            delay_seconds = min(3600, 30 * (2 ** min(max(job.attempts - 1, 0), 7)))
            job.available_at = now + timedelta(seconds=delay_seconds)
            job.updated_at = now
            db.commit()
            failed += 1
            logger.error("evaluation_job_failed owner_scoped=1 job_id=%s error_type=%s attempt=%s", job_id, type(exc).__name__, job.attempts)
    return {"claimed": len(job_ids), "completed": completed, "retried": retried, "failed": failed}
