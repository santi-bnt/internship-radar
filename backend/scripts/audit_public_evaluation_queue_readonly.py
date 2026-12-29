"""Aggregate a read-only snapshot of public scoring freshness and queue state."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import math
import os
import sys

from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, load_only

from app.core.service_identity import is_automation_service_user
from app.db.url import normalize_database_url
from app.models import (
    Job,
    PublicOpportunity,
    PublicOpportunityEvaluation,
    PublicOpportunityEvaluationJob,
    ResumeProfile,
    UserProfile,
)
from app.services.public_opportunity_evaluations import (
    ALGORITHM_VERSION,
    MAX_ATTEMPTS,
    _PROFILE_FIELDS,
    _RESUME_FIELDS,
    _aware,
    profile_ready_for_evaluation,
    profile_version,
    private_opportunity_version,
)

EXPECTED_REVISION = "20261228_45"
OWNER_BATCH_LIMIT = 500


class SafeAuditError(RuntimeError):
    """A preflight failure whose message contains schema metadata only."""


def _version_mismatches(
    *,
    stored_profile: str,
    stored_opportunity: str,
    stored_algorithm: str,
    current_profile: str,
    current_opportunity: str | None,
) -> set[str]:
    mismatches = set()
    if stored_profile != current_profile:
        mismatches.add("profile")
    if current_opportunity is None or stored_opportunity != current_opportunity:
        mismatches.add("opportunity")
    if stored_algorithm != ALGORITHM_VERSION:
        mismatches.add("algorithm")
    return mismatches


def _record_mismatches(counter: Counter[str], mismatches: set[str]) -> None:
    for key in ("profile", "opportunity", "algorithm"):
        if key in mismatches:
            counter[key] += 1
    if len(mismatches) > 1:
        counter["multiple"] += 1


def audit_connection(connection, *, now: datetime | None = None) -> dict[str, object]:
    """Read one bounded snapshot on a transaction that PostgreSQL enforces as read-only."""
    now = now or datetime.now(timezone.utc)
    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
    connection.exec_driver_sql("SET LOCAL statement_timeout = '25s'")
    connection.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
    connection.exec_driver_sql("SET LOCAL idle_in_transaction_session_timeout = '30s'")
    read_only = str(connection.exec_driver_sql("SHOW transaction_read_only").scalar_one()).lower()
    if read_only not in {"on", "true"}:
        raise SafeAuditError("PostgreSQL did not confirm a read-only transaction.")

    with Session(bind=connection, autoflush=False, expire_on_commit=False) as db:
        revision = db.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
        if revision != [EXPECTED_REVISION]:
            found = ",".join(str(item) for item in revision) or "none"
            raise SafeAuditError(
                f"Schema preflight rejected: expected only {EXPECTED_REVISION}; found {found}."
            )

        profile_columns = [UserProfile.owner_user_id, UserProfile.onboarding_status]
        profile_columns.extend(getattr(UserProfile, name) for name in _PROFILE_FIELDS)
        profiles = db.scalars(select(UserProfile).options(load_only(*profile_columns))).all()
        resume_columns = [ResumeProfile.user_id]
        resume_columns.extend(getattr(ResumeProfile, name) for name in _RESUME_FIELDS)
        resumes = db.scalars(select(ResumeProfile).options(load_only(*resume_columns))).all()
        profiles_by_owner = {
            item.owner_user_id: item for item in profiles if item.owner_user_id
        }
        resumes_by_owner = {item.user_id: item for item in resumes if item.user_id}
        owner_versions = {
            owner: profile_version(profile, resumes_by_owner.get(owner))
            for owner, profile in profiles_by_owner.items()
        }
        evaluable_owners = {
            owner
            for owner, profile in profiles_by_owner.items()
            if not is_automation_service_user(owner)
            and profile_ready_for_evaluation(profile, resumes_by_owner.get(owner))
        }

        opportunities = db.execute(
            select(PublicOpportunity.id, PublicOpportunity.payload_hash)
        ).all()
        opportunity_versions = {row_id: payload_hash for row_id, payload_hash in opportunities}
        opportunity_count = len(opportunity_versions)

        private_rows = db.scalars(select(Job).options(load_only(
            Job.id, Job.owner_user_id,
            Job.title, Job.company, Job.country, Job.location, Job.remote_type, Job.remote_regions,
            Job.duration, Job.description, Job.requirements, Job.preferred_qualifications,
            Job.opportunity_type, Job.employment_type, Job.official_status, Job.verification_status,
            Job.verification_method, Job.verified_from_source, Job.source_url, Job.official_apply_url,
            Job.apply_url, Job.canonical_official_url, Job.last_verified_at, Job.posted_at,
            Job.official_posted_at, Job.source_posted_at, Job.first_seen_at, Job.expires_at,
            Job.recycled_posting, Job.is_active, Job.is_target_company, Job.company_priority_bonus,
            Job.remote_scope, Job.remote_countries_allowed, Job.can_work_from_mexico,
            Job.remote_from_mexico_allowed, Job.relocation_required, Job.job_requires_work_in_us,
        ))).all()
        from types import SimpleNamespace

        private_versions = {
            row.id: private_opportunity_version(SimpleNamespace(**{
                name: getattr(row, name) for name in (
                    "title", "company", "country", "location", "remote_type", "remote_regions",
                    "duration", "description", "requirements", "preferred_qualifications",
                    "opportunity_type", "employment_type", "official_status", "verification_status",
                    "verification_method", "verified_from_source", "source_url", "official_apply_url",
                    "apply_url", "canonical_official_url", "last_verified_at", "posted_at",
                    "official_posted_at", "source_posted_at", "first_seen_at", "expires_at",
                    "recycled_posting", "is_active", "is_target_company", "company_priority_bonus",
                    "remote_scope", "remote_countries_allowed", "can_work_from_mexico",
                    "remote_from_mexico_allowed", "relocation_required", "job_requires_work_in_us",
                )
            }))
            for row in private_rows
        }
        private_owners = {row.id: row.owner_user_id for row in private_rows}

        evaluation_rows = db.execute(select(
            PublicOpportunityEvaluation.owner_user_id,
            PublicOpportunityEvaluation.public_opportunity_id,
            PublicOpportunityEvaluation.job_id,
            PublicOpportunityEvaluation.profile_version,
            PublicOpportunityEvaluation.opportunity_version,
            PublicOpportunityEvaluation.algorithm_version,
            PublicOpportunityEvaluation.valid_until,
        )).all()
        evaluation_mismatches: Counter[str] = Counter()
        current_evaluations_by_owner: Counter[str] = Counter()
        current_evaluations = expired_evaluations = stale_evaluations = 0
        public_current_evaluations = private_current_evaluations = 0
        private_stale_evaluations = 0
        for row in evaluation_rows:
            is_private = row.job_id is not None
            mismatches = _version_mismatches(
                stored_profile=row.profile_version,
                stored_opportunity=row.opportunity_version,
                stored_algorithm=row.algorithm_version,
                current_profile=owner_versions.get(
                    row.owner_user_id, profile_version(None, None)
                ),
                current_opportunity=(private_versions if is_private else opportunity_versions).get(
                    row.job_id if is_private else row.public_opportunity_id
                ),
            )
            if is_private and private_owners.get(row.job_id) != row.owner_user_id:
                mismatches.add("opportunity")
            _record_mismatches(evaluation_mismatches, mismatches)
            if mismatches:
                stale_evaluations += 1
                private_stale_evaluations += int(is_private)
                continue
            if row.valid_until is not None and _aware(row.valid_until) <= _aware(now):
                expired_evaluations += 1
                continue
            current_evaluations += 1
            if is_private:
                private_current_evaluations += 1
            else:
                public_current_evaluations += 1
            # Bootstrap progress measures public catalog coverage. Private job
            # evaluations are reported separately and must not advance a
            # user's public opportunity progress bucket.
            if not is_private and row.owner_user_id in evaluable_owners:
                current_evaluations_by_owner[row.owner_user_id] += 1

        job_rows = db.execute(select(
            PublicOpportunityEvaluationJob.owner_user_id,
            PublicOpportunityEvaluationJob.public_opportunity_id,
            PublicOpportunityEvaluationJob.job_id,
            PublicOpportunityEvaluationJob.profile_version,
            PublicOpportunityEvaluationJob.opportunity_version,
            PublicOpportunityEvaluationJob.algorithm_version,
            PublicOpportunityEvaluationJob.status,
            PublicOpportunityEvaluationJob.attempts,
            PublicOpportunityEvaluationJob.available_at,
            PublicOpportunityEvaluationJob.lease_until,
        )).all()
        job_mismatches: Counter[str] = Counter()
        job_statuses: Counter[str] = Counter()
        expired_leases = retry_ready = retry_delayed = retries_exhausted = 0
        service_identity_jobs = 0
        private_jobs = public_jobs = private_stale_jobs = 0
        for row in job_rows:
            job_statuses[row.status] += 1
            is_private = row.job_id is not None
            private_jobs += int(is_private)
            public_jobs += int(not is_private)
            if is_automation_service_user(row.owner_user_id):
                service_identity_jobs += 1
            mismatches = _version_mismatches(
                stored_profile=row.profile_version,
                stored_opportunity=row.opportunity_version,
                stored_algorithm=row.algorithm_version,
                current_profile=owner_versions.get(
                    row.owner_user_id, profile_version(None, None)
                ),
                current_opportunity=(private_versions if is_private else opportunity_versions).get(
                    row.job_id if is_private else row.public_opportunity_id
                ),
            )
            if is_private and private_owners.get(row.job_id) != row.owner_user_id:
                mismatches.add("opportunity")
            _record_mismatches(job_mismatches, mismatches)
            private_stale_jobs += int(is_private and bool(mismatches))
            if (
                row.status == "processing"
                and row.lease_until is not None
                and _aware(row.lease_until) <= _aware(now)
            ):
                expired_leases += 1
            if row.status == "failed":
                if row.attempts >= MAX_ATTEMPTS:
                    retries_exhausted += 1
                elif _aware(row.available_at) <= _aware(now):
                    retry_ready += 1
                else:
                    retry_delayed += 1

        progress_buckets = {
            "0%": 0,
            "1-24%": 0,
            "25-49%": 0,
            "50-74%": 0,
            "75-99%": 0,
            "100%": 0,
        }
        remaining_initial = 0
        for owner in evaluable_owners:
            current_count = min(current_evaluations_by_owner[owner], opportunity_count)
            remaining_initial += max(0, opportunity_count - current_count)
            percent = (100 * current_count / opportunity_count) if opportunity_count else 100
            bucket = (
                "0%" if percent == 0 else
                "1-24%" if percent < 25 else
                "25-49%" if percent < 50 else
                "50-74%" if percent < 75 else
                "75-99%" if percent < 100 else
                "100%"
            )
            progress_buckets[bucket] += 1

        return {
            "revision": revision[0],
            "transaction_read_only": True,
            "algorithm_version": ALGORITHM_VERSION,
            "computed_at_utc": _aware(now).isoformat(),
            "users_with_evaluable_profiles": len(evaluable_owners),
            "public_opportunities": opportunity_count,
            "evaluations": {
                "total": len(evaluation_rows),
                "current": current_evaluations,
                "public_current": public_current_evaluations,
                "private_current": private_current_evaluations,
                "expired_by_valid_until": expired_evaluations,
                "version_stale": stale_evaluations,
                "private_version_stale": private_stale_evaluations,
                "version_discrepancies": dict(sorted(evaluation_mismatches.items())),
            },
            "jobs": {
                "total": len(job_rows),
                "public_targets": public_jobs,
                "private_targets": private_jobs,
                "private_version_stale": private_stale_jobs,
                "pending": job_statuses["queued"] + retry_ready + retry_delayed,
                "queued": job_statuses["queued"],
                "processing": job_statuses["processing"],
                "completed": job_statuses["completed"],
                "failed": job_statuses["failed"],
                "version_discrepancies": dict(sorted(job_mismatches.items())),
                "expired_leases": expired_leases,
                "retry_ready": retry_ready,
                "retry_delayed": retry_delayed,
                "retries_exhausted": retries_exhausted,
                "reserved_service_identity_jobs": service_identity_jobs,
            },
            "anonymous_progress_distribution": progress_buckets,
            "initial_evaluations_remaining_estimate": remaining_initial,
            "estimated_runs_at_500_jobs_per_run_lower_bound": math.ceil(
                remaining_initial / OWNER_BATCH_LIMIT
            ),
            "estimation_note": (
                "Lower bound from currently missing or stale user-opportunity evaluations; "
                "does not include concurrent profile/catalog changes or failed attempts."
            ),
        }


def audit_database(database_url: str) -> dict[str, object]:
    normalized = normalize_database_url(database_url.strip())
    if not normalized:
        raise SafeAuditError("DATABASE_URL is not configured.")
    if make_url(normalized).get_backend_name() != "postgresql":
        raise SafeAuditError("The read-only scoring audit requires PostgreSQL.")
    from sqlalchemy import create_engine

    engine = create_engine(normalized, pool_pre_ping=True, connect_args={"connect_timeout": 5})
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                report = audit_connection(connection)
            finally:
                transaction.rollback()
        return report
    finally:
        engine.dispose()


def main() -> int:
    try:
        report = audit_database(os.environ.get("DATABASE_URL", ""))
    except SafeAuditError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 1
    except Exception as exc:
        # Avoid SQLAlchemy exception text: providers may include connection URLs.
        print(json.dumps({"status": "error", "error_type": type(exc).__name__}, sort_keys=True), file=sys.stderr)
        return 1
    print(json.dumps({"status": "ok", **report}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
