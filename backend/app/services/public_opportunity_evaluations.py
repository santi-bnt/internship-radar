"""Durable, user-isolated scoring for the shared public opportunity catalog."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import logging

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.core.service_identity import AUTOMATION_SERVICE_USER_ID, is_automation_service_user
from app.models import (
    AuthorizedAccount,
    Job,
    OpportunityTracking,
    PublicOpportunity,
    PublicOpportunityEvaluation,
    PublicOpportunityEvaluationJob,
    ResumeProfile,
    UserProfile,
)
from app.services import opportunity_dashboard as dashboard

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
    "skills", "projects", "current_semester",
)
_RESUME_FIELDS = (
    "skills_json", "projects_json", "coursework_json", "certifications_json",
    "experience_json", "github_evidence_json", "education_json",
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


_PRIVATE_JOB_FIELDS = (
    "title", "company", "country", "location", "remote_type", "remote_regions", "duration",
    "description", "requirements", "preferred_qualifications", "opportunity_type",
    "employment_type", "official_status", "verification_status", "verification_method",
    "verified_from_source", "source_url", "official_apply_url", "apply_url",
    "canonical_official_url", "last_verified_at", "posted_at", "official_posted_at",
    "source_posted_at", "first_seen_at", "expires_at", "recycled_posting", "is_active",
    "is_target_company", "company_priority_bonus", "remote_scope", "remote_countries_allowed",
    "can_work_from_mexico", "remote_from_mexico_allowed", "relocation_required", "job_requires_work_in_us",
)


def private_opportunity_version(job: Job) -> str:
    """Hash scoring-relevant private posting inputs without persisting their contents."""
    return _stable_hash({name: getattr(job, name, None) for name in _PRIVATE_JOB_FIELDS})


def next_private_valid_until(job: Job, now: datetime) -> datetime | None:
    boundaries: list[datetime] = []
    first_seen = getattr(job, "first_seen_at", None)
    if first_seen:
        boundaries.append(_aware(first_seen) + timedelta(days=7, microseconds=1))
    for name in ("official_posted_at", "source_posted_at", "posted_at"):
        posted_at = getattr(job, name, None)
        if posted_at:
            posted_at = _aware(posted_at)
            boundaries.extend(posted_at + timedelta(days=days, microseconds=1) for days in (8, 22, 46, 91))
    verified_at = getattr(job, "last_verified_at", None)
    if verified_at:
        boundaries.append(_aware(verified_at) + timedelta(days=1, microseconds=1))
    expires_at = getattr(job, "expires_at", None)
    if expires_at:
        boundaries.append(_aware(expires_at) + timedelta(microseconds=1))
    future = [value for value in boundaries if _aware(value) > _aware(now)]
    return min(future) if future else None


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


def _queue_target_work(
    db: Session,
    owner: str,
    entries: list[tuple[int, str]],
    *,
    target_field: str,
    profile_ver: str,
    now: datetime,
) -> dict[str, int]:
    if not entries:
        return {"stale": 0, "queued": 0}
    target_column = getattr(PublicOpportunityEvaluationJob, target_field)
    ids = [target_id for target_id, _ in entries]
    existing = {
        getattr(item, target_field): item
        for item in db.scalars(select(PublicOpportunityEvaluationJob).where(
            PublicOpportunityEvaluationJob.owner_user_id == owner,
            target_column.in_(ids),
        ).with_for_update())
    }
    missing_values: list[dict] = []
    queued = 0
    for target_id, current_opportunity_version in entries:
        item = existing.get(target_id)
        values = {
            "owner_user_id": owner,
            "public_opportunity_id": target_id if target_field == "public_opportunity_id" else None,
            "job_id": target_id if target_field == "job_id" else None,
            "profile_version": profile_ver,
            "opportunity_version": current_opportunity_version,
            "algorithm_version": ALGORITHM_VERSION,
        }
        if item is None:
            missing_values.append(values | {
                "status": "queued", "attempts": 0, "available_at": now,
                "created_at": now, "updated_at": now,
            })
            queued += 1
            continue
        versions_changed = (
            item.profile_version != profile_ver
            or item.opportunity_version != current_opportunity_version
            or item.algorithm_version != ALGORITHM_VERSION
        )
        retry_due = item.status == "failed" and item.attempts < MAX_ATTEMPTS and _aware(item.available_at) <= _aware(now)
        if versions_changed or item.status == "completed" or retry_due:
            item.profile_version = profile_ver
            item.opportunity_version = current_opportunity_version
            item.algorithm_version = ALGORITHM_VERSION
            item.status = "queued"
            item.available_at = now
            item.lease_until = None
            item.last_error_code = None
            if versions_changed:
                item.attempts = 0
            item.updated_at = now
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
                    index_elements=["owner_user_id", target_field]
                )
                db.execute(statement)
    db.flush()
    return {"stale": len(entries), "queued": queued}


def enqueue_owner_evaluations(
    db: Session,
    owner: str,
    *,
    now: datetime | None = None,
    limit: int | None = None,
    include_public: bool = True,
    private_job_ids: set[int] | None = None,
) -> dict[str, int]:
    """Queue stale public and private scores without running scoring in HTTP."""
    if is_automation_service_user(owner):
        return {"stale": 0, "queued": 0}
    now = now or datetime.now(timezone.utc)
    if limit is not None and limit < 1:
        raise ValueError("limit must be positive")
    profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
    resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
    if not profile_ready_for_evaluation(profile, resume):
        return {"stale": 0, "queued": 0}
    current_profile_version = profile_version(profile, resume)
    public_budget = None if limit is None else (limit + 1) // 2
    private_budget = 100 if limit is None else limit // 2
    if private_job_ids is not None and private_budget == 0:
        private_budget = 1
    if limit == 1 and private_job_ids is None:
        public_budget, private_budget = ((1, 0) if int(_aware(now).timestamp() // (6 * 60 * 60)) % 2 == 0 else (0, 1))

    public_result = {"stale": 0, "queued": 0}
    first_public_ids: list[int] = []
    if include_public and public_budget != 0:
        current_evaluation = and_(
            PublicOpportunityEvaluation.public_opportunity_id == PublicOpportunity.id,
            PublicOpportunityEvaluation.owner_user_id == owner,
            PublicOpportunityEvaluation.profile_version == current_profile_version,
            PublicOpportunityEvaluation.opportunity_version == PublicOpportunity.payload_hash,
            PublicOpportunityEvaluation.algorithm_version == ALGORITHM_VERSION,
            or_(PublicOpportunityEvaluation.valid_until.is_(None), PublicOpportunityEvaluation.valid_until > now),
        )
        statement = select(PublicOpportunity).outerjoin(
            PublicOpportunityEvaluation, current_evaluation
        ).where(PublicOpportunityEvaluation.id.is_(None)).order_by(PublicOpportunity.id)
        if public_budget is not None:
            statement = statement.limit(public_budget)
        rows = db.scalars(statement).all()
        first_public_ids = [row.id for row in rows]
        public_result = _queue_target_work(
            db, owner, [(row.id, opportunity_version(row)) for row in rows],
            target_field="public_opportunity_id", profile_ver=current_profile_version, now=now,
        )

    private_result = {"stale": 0, "queued": 0}
    if private_budget != 0:
        public_urls = {
            dashboard.canonical_url(url)
            for url in db.scalars(select(PublicOpportunity.official_url))
            if url
        }
        tracked = select(OpportunityTracking.job_id).where(OpportunityTracking.owner_user_id == owner)
        statement = select(Job).where(
            Job.owner_user_id == owner,
            or_(Job.opportunity_type == "research", Job.status.in_(("saved", "applied")), Job.id.in_(tracked)),
        )
        if private_job_ids is not None:
            if not private_job_ids:
                return {"stale": public_result["stale"], "queued": public_result["queued"]}
            statement = statement.where(Job.id.in_(private_job_ids))
        statement = statement.order_by(Job.id)
        scan_limit = private_budget
        entries: list[tuple[int, str]] = []
        last_id = 0
        explicit = private_job_ids is not None
        while len(entries) < scan_limit:
            chunk_query = statement
            if not explicit:
                chunk_query = chunk_query.where(Job.id > last_id).limit(min(250, scan_limit - len(entries) + 50))
            candidate_jobs = db.scalars(chunk_query).all()
            if not candidate_jobs:
                break
            ids = [item.id for item in candidate_jobs]
            last_id = max(ids)
            current_rows = {
                item.job_id: item
                for item in db.scalars(select(PublicOpportunityEvaluation).where(
                    PublicOpportunityEvaluation.owner_user_id == owner,
                    PublicOpportunityEvaluation.job_id.in_(ids),
                    PublicOpportunityEvaluation.profile_version == current_profile_version,
                    PublicOpportunityEvaluation.algorithm_version == ALGORITHM_VERSION,
                    or_(PublicOpportunityEvaluation.valid_until.is_(None), PublicOpportunityEvaluation.valid_until > now),
                ))
            }
            existing_jobs = {
                item.job_id: item
                for item in db.scalars(select(PublicOpportunityEvaluationJob).where(
                    PublicOpportunityEvaluationJob.owner_user_id == owner,
                    PublicOpportunityEvaluationJob.job_id.in_(ids),
                ))
            }
            for private_job in candidate_jobs:
                url = private_job.canonical_official_url or private_job.research_url or private_job.apply_url or private_job.source_url
                if url and dashboard.canonical_url(url) in public_urls:
                    continue
                current_version = private_opportunity_version(private_job)
                evaluation = current_rows.get(private_job.id)
                if evaluation is not None and evaluation.opportunity_version == current_version:
                    continue
                queue_item = existing_jobs.get(private_job.id)
                if (
                    queue_item is not None
                    and queue_item.profile_version == current_profile_version
                    and queue_item.opportunity_version == current_version
                    and queue_item.algorithm_version == ALGORITHM_VERSION
                    and queue_item.status == "failed"
                    and queue_item.attempts >= MAX_ATTEMPTS
                ):
                    continue
                entries.append((private_job.id, current_version))
                if explicit or len(entries) >= scan_limit:
                    break
            if explicit:
                break
            if len(candidate_jobs) < min(250, scan_limit - len(entries) + 50):
                break
        private_result = _queue_target_work(
            db, owner, entries, target_field="job_id", profile_ver=current_profile_version, now=now,
        )
    if include_public and limit is not None and limit > 1:
        remaining = max(0, limit - public_result["stale"] - private_result["stale"])
        if remaining:
            current_evaluation = and_(
                PublicOpportunityEvaluation.public_opportunity_id == PublicOpportunity.id,
                PublicOpportunityEvaluation.owner_user_id == owner,
                PublicOpportunityEvaluation.profile_version == current_profile_version,
                PublicOpportunityEvaluation.opportunity_version == PublicOpportunity.payload_hash,
                PublicOpportunityEvaluation.algorithm_version == ALGORITHM_VERSION,
                or_(PublicOpportunityEvaluation.valid_until.is_(None), PublicOpportunityEvaluation.valid_until > now),
            )
            statement = select(PublicOpportunity).outerjoin(
                PublicOpportunityEvaluation, current_evaluation
            ).where(PublicOpportunityEvaluation.id.is_(None)).order_by(PublicOpportunity.id)
            if first_public_ids:
                statement = statement.where(PublicOpportunity.id.not_in(first_public_ids))
            rows = db.scalars(statement.limit(remaining)).all()
            additional = _queue_target_work(
                db, owner, [(row.id, opportunity_version(row)) for row in rows],
                target_field="public_opportunity_id", profile_ver=current_profile_version, now=now,
            )
            public_result["stale"] += additional["stale"]
            public_result["queued"] += additional["queued"]
    return {
        "stale": public_result["stale"] + private_result["stale"],
        "queued": public_result["queued"] + private_result["queued"],
    }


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
    target_kind = case((PublicOpportunityEvaluationJob.job_id.is_not(None), 1), else_=0)
    ranked_ready = select(
        PublicOpportunityEvaluationJob.id.label("job_id"),
        func.row_number().over(
            partition_by=(PublicOpportunityEvaluationJob.owner_user_id, target_kind),
            order_by=(PublicOpportunityEvaluationJob.available_at, PublicOpportunityEvaluationJob.id),
        ).label("owner_turn"),
    ).where(
        ready,
        PublicOpportunityEvaluationJob.owner_user_id != AUTOMATION_SERVICE_USER_ID,
    ).subquery()
    jobs = db.scalars(
        select(PublicOpportunityEvaluationJob)
        .join(ranked_ready, ranked_ready.c.job_id == PublicOpportunityEvaluationJob.id)
        .order_by(ranked_ready.c.owner_turn, target_kind, PublicOpportunityEvaluationJob.available_at, PublicOpportunityEvaluationJob.id)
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
    from app.services.shared_opportunities import _private_job_evaluation, _profile_evaluation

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
            private_job_id = job.job_id
            profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner))
            resume = db.scalar(select(ResumeProfile).where(ResumeProfile.user_id == owner))
            row = db.get(PublicOpportunity, public_id) if public_id is not None else None
            private_job = db.scalar(select(Job).where(Job.id == private_job_id, Job.owner_user_id == owner)) if private_job_id is not None else None
            if row is None and private_job is None:
                job.status = "completed"
                job.lease_until = None
                db.commit()
                completed += 1
                continue
            current_profile_version = profile_version(profile, resume)
            current_opportunity_version = opportunity_version(row) if row is not None else private_opportunity_version(private_job)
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

            result = _profile_evaluation(row, profile, resume) if row is not None else _private_job_evaluation(private_job, profile, resume)
            evaluation_field = "public_opportunity_id" if row is not None else "job_id"
            evaluation_target_id = row.id if row is not None else private_job.id
            evaluation = db.scalar(select(PublicOpportunityEvaluation).where(
                PublicOpportunityEvaluation.owner_user_id == owner,
                getattr(PublicOpportunityEvaluation, evaluation_field) == evaluation_target_id,
            ).with_for_update())
            if evaluation is None:
                evaluation = PublicOpportunityEvaluation(
                    owner_user_id=owner,
                    public_opportunity_id=evaluation_target_id if row is not None else None,
                    job_id=evaluation_target_id if row is None else None,
                )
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
            evaluation.valid_until = next_valid_until(row, now) if row is not None else next_private_valid_until(private_job, now)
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
