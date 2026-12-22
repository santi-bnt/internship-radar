"""Shared public opportunity catalog, separate from candidate-owned records."""
from datetime import date, datetime, timezone

from sqlalchemy import Date, DateTime, Index, JSON, String, Text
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
