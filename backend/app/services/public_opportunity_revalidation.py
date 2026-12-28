"""Durable, public-only revalidation for the shared opportunity catalog."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.models import PublicOpportunity, PublicOpportunityRevalidationJob
from app.services.public_opportunity_catalog import public_payload_hash
from app.services.verification import verify_official_application

MAX_ATTEMPTS = 5
OPEN_RECHECK_AFTER = timedelta(hours=24)
TERMINAL_RECHECK_AFTER = timedelta(days=30)
UNKNOWN_RETRY_AFTER = timedelta(hours=6)
LEASE_DURATION = timedelta(minutes=15)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _public_payload(row: PublicOpportunity) -> dict[str, object]:
    return {
        "source_key": row.source_key,
        "external_key": row.external_key,
        "company": row.company,
        "title": row.title,
        "description": row.description,
        "location": row.location,
        "country": row.country,
        "category": row.category,
        "official_url": row.official_url,
        "posted_date": row.posted_date.isoformat() if row.posted_date else None,
        "deadline": row.deadline.isoformat() if row.deadline else None,
        "status": row.status,
        "evidence_source": row.evidence_source,
        "evidence_url": row.evidence_url,
        "evidence_checked_at": _aware(row.evidence_checked_at).isoformat() if row.evidence_checked_at else None,
    }


def enqueue_public_revalidations(
    db: Session,
    *,
    limit: int = 500,
    now: datetime | None = None,
) -> dict[str, int]:
    """Add or refresh a bounded set of durable jobs for new/changed public rows."""
    if not 1 <= limit <= 10_000:
        raise ValueError("limit must be between 1 and 10000")
    now = now or datetime.now(timezone.utc)
    # Find rows with no queue record at all. A changed row already has a
    # unique queue record and is reset in the separate version-mismatch pass.
    existing_job = PublicOpportunityRevalidationJob.public_opportunity_id == PublicOpportunity.id
    rows = list(db.execute(
        select(PublicOpportunity, PublicOpportunityRevalidationJob)
        .outerjoin(PublicOpportunityRevalidationJob, existing_job)
        .where(PublicOpportunityRevalidationJob.id.is_(None))
        .order_by(PublicOpportunity.id)
        .limit(limit)
        .with_for_update(of=PublicOpportunity, skip_locked=True)
    ))
    queued = 0
    for row, _ in rows:
        db.add(PublicOpportunityRevalidationJob(
            public_opportunity_id=row.id,
            opportunity_version=row.payload_hash,
            status="queued",
            attempts=0,
            available_at=now,
            created_at=now,
            updated_at=now,
        ))
        queued += 1
    db.flush()

    # Changed opportunities keep their stable catalog ID; only the public
    # evidence version changes and invalidates its prior check.
    changed = db.scalars(
        select(PublicOpportunityRevalidationJob)
        .join(PublicOpportunity, PublicOpportunity.id == PublicOpportunityRevalidationJob.public_opportunity_id)
        .where(PublicOpportunityRevalidationJob.opportunity_version != PublicOpportunity.payload_hash)
        .order_by(PublicOpportunity.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    ).all()
    for job in changed:
        row = db.get(PublicOpportunity, job.public_opportunity_id)
        if row is None:
            continue
        job.opportunity_version = row.payload_hash
        job.status = "queued"
        job.attempts = 0
        job.available_at = now
        job.lease_until = None
        job.last_error_code = None
        job.updated_at = now
        queued += 1

    # A poison URL may exhaust its bounded retry budget. Once its backoff
    # expires, make one new bounded attempt cycle instead of leaving it stuck
    # forever. The error remains an opaque class name, never a response body.
    exhausted = db.scalars(
        select(PublicOpportunityRevalidationJob)
        .where(
            PublicOpportunityRevalidationJob.status == "failed",
            PublicOpportunityRevalidationJob.attempts >= MAX_ATTEMPTS,
            PublicOpportunityRevalidationJob.available_at <= now,
        )
        .order_by(PublicOpportunityRevalidationJob.available_at, PublicOpportunityRevalidationJob.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    ).all()
    for job in exhausted:
        job.status = "queued"
        job.attempts = 0
        job.available_at = now
        job.lease_until = None
        job.updated_at = now
        queued += 1
    db.flush()
    return {
        "queued_or_reset": queued,
        "new_rows": len(rows),
        "changed_rows": len(changed),
        "retry_cycles_reset": len(exhausted),
    }


def _claim(db: Session, *, batch_size: int, now: datetime) -> list[int]:
    ready = or_(
        and_(PublicOpportunityRevalidationJob.status == "queued", PublicOpportunityRevalidationJob.available_at <= now),
        and_(PublicOpportunityRevalidationJob.status == "failed", PublicOpportunityRevalidationJob.attempts < MAX_ATTEMPTS, PublicOpportunityRevalidationJob.available_at <= now),
        and_(PublicOpportunityRevalidationJob.status == "processing", PublicOpportunityRevalidationJob.lease_until <= now),
    )
    jobs = db.scalars(
        select(PublicOpportunityRevalidationJob)
        .where(ready)
        .order_by(PublicOpportunityRevalidationJob.available_at, PublicOpportunityRevalidationJob.id)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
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


async def process_public_revalidation_batch(
    db: Session,
    *,
    batch_size: int = 20,
    now: datetime | None = None,
) -> dict[str, int]:
    """Verify official URLs concurrently but checkpoint each result separately."""
    if not 1 <= batch_size <= 100:
        raise ValueError("batch_size must be between 1 and 100")
    now = now or datetime.now(timezone.utc)
    job_ids = _claim(db, batch_size=batch_size, now=now)
    verified_open = verified_terminal = unknown = failed = 0
    candidates: list[tuple[int, str, str, str | None, datetime | None]] = []
    for job_id in job_ids:
        job = db.get(PublicOpportunityRevalidationJob, job_id)
        if job is None or job.status != "processing":
            continue
        row = db.get(PublicOpportunity, job.public_opportunity_id)
        if row is None:
            db.delete(job)
            db.commit()
            continue
        if row.payload_hash != job.opportunity_version:
            job.opportunity_version = row.payload_hash
            job.status = "queued"
            job.attempts = 0
            job.available_at = now
            job.lease_until = None
            job.updated_at = now
            db.commit()
            continue
        expires_at = datetime.combine(row.deadline, time.max, tzinfo=timezone.utc) if row.deadline else None
        candidates.append((job_id, row.official_url, row.title, row.external_key or None, expires_at))

    async def verify_one(candidate, semaphore):
        job_id, url, title, external_key, expires_at = candidate
        async with semaphore:
            try:
                result = await verify_official_application(url, title, external_key, expires_at)
                return job_id, result, None
            except Exception as exc:
                return job_id, None, exc

    db.commit()
    semaphore = asyncio.Semaphore(5)
    results = await asyncio.gather(*(verify_one(candidate, semaphore) for candidate in candidates))
    for job_id, result, error in results:
        job = db.get(PublicOpportunityRevalidationJob, job_id)
        if job is None or job.status != "processing":
            continue
        row = db.get(PublicOpportunity, job.public_opportunity_id)
        if row is None:
            db.delete(job)
            db.commit()
            continue
        if row.payload_hash != job.opportunity_version:
            job.opportunity_version = row.payload_hash
            job.status = "queued"
            job.attempts = 0
            job.available_at = now
            job.lease_until = None
            job.updated_at = now
            db.commit()
            continue
        if error is not None:
            job.status = "failed"
            job.last_error_code = type(error).__name__[:80]
            job.available_at = now + timedelta(seconds=min(3600, 30 * 2 ** min(job.attempts - 1, 7)))
            job.lease_until = None
            job.updated_at = now
            db.commit()
            failed += 1
            continue
        if result is None:
            raise RuntimeError("Verification result unexpectedly missing")
        status = str(result.official_status or "unknown").casefold()
        verified = result.verification_status == "verified"
        if verified and status == "open":
            row.status = "open"
            row.evidence_source = result.verification_method
            row.evidence_url = result.official_apply_url or row.official_url
            row.evidence_checked_at = result.last_verified_at
            next_check = OPEN_RECHECK_AFTER
            verified_open += 1
        elif verified and status in {"closed", "expired", "unavailable"}:
            row.status = "expired" if status == "expired" else "closed"
            row.evidence_source = result.verification_method
            row.evidence_url = result.official_apply_url or row.official_url
            row.evidence_checked_at = result.last_verified_at
            next_check = TERMINAL_RECHECK_AFTER
            verified_terminal += 1
        else:
            # Historical timestamps remain historical; only conclusive checks
            # move evidence_checked_at forward or can set an open state.
            row.status = "unknown"
            next_check = UNKNOWN_RETRY_AFTER
            unknown += 1
            job.last_error_code = str(result.verification_status or "unknown")[:80]
        row.payload_hash = public_payload_hash(_public_payload(row))
        job.opportunity_version = row.payload_hash
        job.status = "queued"
        job.attempts = 0
        job.available_at = now + next_check
        job.lease_until = None
        job.updated_at = now
        db.commit()
    return {
        "claimed": len(job_ids),
        "verified_open": verified_open,
        "verified_terminal": verified_terminal,
        "unknown": unknown,
        "failed": failed,
    }


def revalidation_schema_problems(engine) -> list[str]:
    """Return structural incompatibilities without changing the database."""
    from sqlalchemy import inspect

    inspector = inspect(engine)
    if "public_opportunity_revalidation_jobs" not in inspector.get_table_names():
        return ["missing table public_opportunity_revalidation_jobs"]
    columns = {column["name"] for column in inspector.get_columns("public_opportunity_revalidation_jobs")}
    expected = {
        "id", "public_opportunity_id", "opportunity_version", "status", "attempts",
        "available_at", "lease_until", "last_error_code", "created_at", "updated_at",
    }
    problems = [f"missing column {column}" for column in sorted(expected - columns)]
    unique_sets = {
        tuple(sorted(item.get("column_names") or []))
        for item in inspector.get_unique_constraints("public_opportunity_revalidation_jobs")
    }
    if ("public_opportunity_id",) not in unique_sets:
        problems.append("missing unique public_opportunity_id constraint")
    indexes = {
        index["name"]: tuple(index.get("column_names") or [])
        for index in inspector.get_indexes("public_opportunity_revalidation_jobs")
    }
    if indexes.get("ix_public_revalidation_job_ready") != ("status", "available_at", "lease_until"):
        problems.append("missing ready-work index")
    fks = inspector.get_foreign_keys("public_opportunity_revalidation_jobs")
    if not any(
        fk.get("referred_table") == "public_opportunities"
        and fk.get("constrained_columns") == ["public_opportunity_id"]
        for fk in fks
    ):
        problems.append("missing public opportunity foreign key")
    return problems
