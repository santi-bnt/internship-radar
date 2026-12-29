"""Shared public opportunity catalog, separate from candidate-owned records."""
from datetime import date, datetime, timezone

from sqlalchemy import CheckConstraint, Date, DateTime, Float, ForeignKey, ForeignKeyConstraint, Index, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class PublicOpportunity(Base):
    __tablename__ = "public_opportunities"
    __table_args__ = (
        Index("uq_public_opportunities_identity", "source_key", "external_key", "official_url", unique=True),
        Index("ix_public_opportunities_company", "company"),
        Index("ix_public_opportunities_country", "country"),
        Index("ix_public_opportunities_type", "category"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_key: Mapped[str] = mapped_column(String(180), nullable=False)
    external_key: Mapped[str] = mapped_column(String(512), nullable=False)
    company: Mapped[str] = mapped_column(String(180), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    location: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    country: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    category: Mapped[str] = mapped_column(String(80), nullable=False, default="job")
    official_url: Mapped[str] = mapped_column(Text, nullable=False)
    posted_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    deadline: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(40), nullable=False, default="unknown")
    evidence_source: Mapped[str] = mapped_column(String(180), nullable=False, default="")
    evidence_url: Mapped[str] = mapped_column(Text, nullable=False, default="")
    evidence_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class PublicOpportunityTracking(Base):
    """Private, owner-scoped assessment and actions for a shared posting."""
    __tablename__ = "public_opportunity_tracking"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "public_opportunity_id", name="uq_public_tracking_owner_opportunity"),
        Index("ix_public_opportunity_tracking_owner_user_id", "owner_user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(160), nullable=False)
    public_opportunity_id: Mapped[int] = mapped_column(ForeignKey("public_opportunities.id", ondelete="CASCADE"), nullable=False)
    materialized_job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True, unique=True)
    details: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


class PublicOpportunityEvaluation(Base):
    """Latest owner-scoped evaluation; contains results, never profile source data."""
    __tablename__ = "public_opportunity_evaluations"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "public_opportunity_id", name="uq_public_evaluation_owner_opportunity"),
        UniqueConstraint("owner_user_id", "job_id", name="uq_private_evaluation_owner_job"),
        ForeignKeyConstraint(["job_id", "owner_user_id"], ["jobs.id", "jobs.owner_user_id"], ondelete="CASCADE"),
        CheckConstraint(
            "(public_opportunity_id IS NOT NULL AND job_id IS NULL) OR "
            "(public_opportunity_id IS NULL AND job_id IS NOT NULL)",
            name="ck_opportunity_evaluation_one_target",
        ),
        CheckConstraint("score >= 0 AND score <= 100", name="ck_opportunity_evaluation_score_range"),
        Index("ix_public_evaluation_owner_score", "owner_user_id", "score"),
        Index("ix_public_evaluation_owner_eligibility", "owner_user_id", "eligibility_status"),
        Index("ix_private_evaluation_owner_score", "owner_user_id", "job_id", "score"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(160), nullable=False)
    public_opportunity_id: Mapped[int | None] = mapped_column(
        ForeignKey("public_opportunities.id", ondelete="CASCADE"), nullable=True
    )
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    profile_version: Mapped[str] = mapped_column(String(64), nullable=False)
    opportunity_version: Mapped[str] = mapped_column(String(64), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(64), nullable=False)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    eligibility_status: Mapped[str] = mapped_column(String(40), nullable=False)
    recommendation: Mapped[str] = mapped_column(String(100), nullable=False)
    result: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PublicOpportunityEvaluationJob(Base):
    """Durable, coalescing work item recoverable after worker interruption."""
    __tablename__ = "public_opportunity_evaluation_jobs"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "public_opportunity_id", name="uq_public_evaluation_job_owner_opportunity"),
        UniqueConstraint("owner_user_id", "job_id", name="uq_private_evaluation_job_owner_job"),
        ForeignKeyConstraint(["job_id", "owner_user_id"], ["jobs.id", "jobs.owner_user_id"], ondelete="CASCADE"),
        CheckConstraint(
            "(public_opportunity_id IS NOT NULL AND job_id IS NULL) OR "
            "(public_opportunity_id IS NULL AND job_id IS NOT NULL)",
            name="ck_opportunity_evaluation_job_one_target",
        ),
        CheckConstraint("status IN ('queued', 'processing', 'completed', 'failed')", name="ck_public_evaluation_job_status"),
        CheckConstraint("attempts >= 0", name="ck_public_evaluation_job_attempts_nonnegative"),
        Index("ix_public_evaluation_job_ready", "status", "available_at", "lease_until"),
        Index("ix_public_evaluation_job_owner", "owner_user_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(160), nullable=False)
    public_opportunity_id: Mapped[int | None] = mapped_column(
        ForeignKey("public_opportunities.id", ondelete="CASCADE"), nullable=True
    )
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    profile_version: Mapped[str] = mapped_column(String(64), nullable=False)
    opportunity_version: Mapped[str] = mapped_column(String(64), nullable=False)
    algorithm_version: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)


class PublicOpportunityRevalidationJob(Base):
    """Shared, durable verification checkpoint for each public catalog row."""
    __tablename__ = "public_opportunity_revalidation_jobs"
    __table_args__ = (
        UniqueConstraint("public_opportunity_id", name="uq_public_revalidation_opportunity"),
        CheckConstraint("status IN ('queued', 'processing', 'failed')", name="ck_public_revalidation_job_status"),
        CheckConstraint("attempts >= 0", name="ck_public_revalidation_job_attempts_nonnegative"),
        Index("ix_public_revalidation_job_ready", "status", "available_at", "lease_until"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    public_opportunity_id: Mapped[int] = mapped_column(
        ForeignKey("public_opportunities.id", ondelete="CASCADE"), nullable=False
    )
    opportunity_version: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
