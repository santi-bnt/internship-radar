"""Allowlisted, privacy-filtered export and idempotent shared-catalog import."""
from __future__ import annotations

from datetime import date, datetime, timezone
from hashlib import sha256
import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlparse

from sqlalchemy import and_, inspect, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models import Job, PublicOpportunity

EXPORT_SCHEMA_VERSION = 1
PUBLIC_FIELDS = frozenset({
    "source_key", "external_key", "company", "title", "description", "location",
    "country", "category", "official_url", "posted_date", "deadline", "status",
    "evidence_source", "evidence_url", "evidence_checked_at", "payload_hash",
})
_PRIVATE_MARKERS = re.compile(
    r"(?i)(santiago benavent|santi-bnt|candidate@example\.com|"
    r"resume_email|notification_email|primary-user|auth[_ -]?token|"
    r"password\s*:|api[_ -]?key\s*:|\bskills_json\b|\bprojects_json\b)"
)
_EMAIL = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
_PHONE = re.compile(
    r"(?<!\w)(?:(?:\+|00)\d{1,3}[ .()-]?)?\(?\d{2,4}\)?[ .-]\d{3,4}[ .-]\d{3,4}(?!\w)"
)
_PRIVATE_SOURCE = re.compile(r"(?i)(candidate[_ -]?(?:recruiter|reference|contact)|linkedin[_ -]?candidate)")
_SENSITIVE_QUERY_KEYS = {"token", "access_token", "api_key", "key", "secret", "session", "email", "phone"}


def _date(value: date | datetime | None) -> str | None:
    if isinstance(value, datetime):
        normalized = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        return normalized.isoformat()
    return value.isoformat() if value is not None else None


def _calendar_date(value: date | datetime | None) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    return value.isoformat() if value is not None else None


def _safe_text(value: Any, *, field: str, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) > limit:
        text = text[:limit]
    if _PRIVATE_MARKERS.search(text):
        raise ValueError(f"Private-data marker found in public opportunity field {field}")
    if field != "description" and (_EMAIL.search(text) or _PHONE.search(text)):
        raise ValueError(f"Possible personal contact data found in public opportunity field {field}")
    return text


def _public_description(value: Any) -> str:
    text = _safe_text(value, field="description", limit=16000)
    # Contact details embedded in an otherwise public job description are not
    # needed to identify or apply to the posting; keep the posting and redact.
    text = _EMAIL.sub("[contact removed]", text)
    text = _PHONE.sub("[contact removed]", text)
    return text


def _official_url(job: Job) -> str:
    value = str(job.official_apply_url or job.application_url or job.apply_url or job.source_url or "").strip()
    parsed = urlparse(value)
    if (
        parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password
        or _EMAIL.search(value) or _PHONE.search(value)
        or any(key.casefold() in _SENSITIVE_QUERY_KEYS for key, _ in parse_qsl(parsed.query))
    ):
        raise ValueError(f"Opportunity {job.id} has no safe HTTPS public URL")
    if _PRIVATE_MARKERS.search(value):
        raise ValueError(f"Private-data marker found in public URL for opportunity {job.id}")
    return value


def public_payload_hash(payload: dict[str, Any]) -> str:
    material = {key: payload[key] for key in PUBLIC_FIELDS if key != "payload_hash"}
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256(encoded.encode("utf-8")).hexdigest()


def public_payload(job: Job) -> dict[str, Any]:
    """Construct exactly the allowlisted payload; never serialize ORM objects."""
    source = _safe_text(job.discovered_from_source or job.source_name, field="source_key", limit=180)
    evidence_source = _safe_text(job.verified_from_source or job.discovered_from_source or job.source_name, field="evidence_source", limit=180)
    if _PRIVATE_SOURCE.search(source) or _PRIVATE_SOURCE.search(evidence_source):
        raise ValueError("Private-data marker found in public source field")
    external = _safe_text(job.external_id or job.ats_requisition_id or "", field="external_key", limit=512)
    url = _official_url(job)
    identity = external or url
    evidence_url = str(job.original_source_url or job.source_url or url).strip()
    evidence_parsed = urlparse(evidence_url)
    if (
        not evidence_url
        or evidence_parsed.scheme != "https"
        or not evidence_parsed.netloc
        or _PRIVATE_MARKERS.search(evidence_url)
        or _EMAIL.search(evidence_url)
        or _PHONE.search(evidence_url)
        or any(key.casefold() in _SENSITIVE_QUERY_KEYS for key, _ in parse_qsl(evidence_parsed.query))
    ):
        evidence_url = url
    description = _public_description(job.description)
    payload = {
        "source_key": source,
        "external_key": identity,
        "company": _safe_text(job.company, field="company", limit=180),
        "title": _safe_text(job.title, field="title", limit=300),
        "description": description,
        "location": _safe_text(job.location, field="location", limit=500),
        "country": _safe_text(job.country, field="country", limit=120),
        "category": _safe_text(job.opportunity_type or "job", field="category", limit=80),
        "official_url": url,
        "posted_date": _calendar_date(job.official_posted_at or job.posted_at),
        "deadline": _calendar_date(job.application_deadline),
        "status": _safe_text(
            job.official_status if job.last_verified_at and job.verified_from_source else "unknown",
            field="status",
            limit=40,
        ),
        "evidence_source": evidence_source,
        "evidence_url": evidence_url,
        "evidence_checked_at": _date(job.last_verified_at),
    }
    if set(payload) != PUBLIC_FIELDS - {"payload_hash"}:
        raise AssertionError("Public opportunity field allowlist drifted")
    payload["payload_hash"] = public_payload_hash(payload)
    return payload


def export_public_opportunities(db: Session, *, owner_user_id: str | None = None) -> dict[str, Any]:
    statement = select(Job)
    if owner_user_id is not None:
        statement = statement.where(Job.owner_user_id == owner_user_id)
    jobs = list(db.scalars(statement.order_by(Job.id)))
    by_identity: dict[tuple[str, str], dict[str, Any]] = {}
    excluded: dict[str, int] = {}
    for job in jobs:
        try:
            payload = public_payload(job)
        except ValueError as exc:
            # Avoid emitting source content or IDs to logs; only the stable
            # validation reason is included in the export summary.
            message = str(exc)
            if "HTTPS public URL" in message:
                reason = "missing_safe_https_url"
            elif "Private-data marker" in message:
                reason = "private_marker"
            elif "personal contact data" in message:
                reason = "contact_data_outside_description"
            else:
                reason = "validation_error"
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        identity = (
            payload["source_key"].casefold(),
            payload["external_key"].casefold(),
            payload["official_url"].casefold().rstrip("/"),
        )
        current = by_identity.get(identity)
        rank = lambda row: (
            row["evidence_checked_at"] or "",
            row["status"].casefold() != "unknown",
            bool(row["deadline"]),
            bool(row["posted_date"]),
            len(row["description"]),
        )
        if current is None or rank(payload) > rank(current):
            by_identity[identity] = payload
    rows = [by_identity[key] for key in sorted(by_identity)]
    return {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "count": len(rows),
        "source_rows": len(jobs),
        "deduplicated_count": max(0, len(jobs) - sum(excluded.values()) - len(rows)),
        "excluded_count": sum(excluded.values()),
        "excluded_reasons": excluded,
        "opportunities": rows,
    }


def validate_public_catalog_schema(engine) -> dict[str, Any]:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "public_opportunities" not in tables:
        raise RuntimeError("Neon schema is missing public_opportunities; apply Alembic migrations first")
    inspected_columns = inspector.get_columns("public_opportunities")
    columns = {column["name"] for column in inspected_columns}
    expected = PUBLIC_FIELDS | {"id", "imported_at"}
    if columns != expected:
        raise RuntimeError("Neon public_opportunities schema does not match the allowlisted model")
    nullable = {column["name"]: bool(column["nullable"]) for column in inspected_columns}
    expected_nullable = {"posted_date", "deadline", "evidence_checked_at"}
    if {name for name, is_nullable in nullable.items() if is_nullable} != expected_nullable:
        raise RuntimeError("Public catalog nullability does not match the reviewed schema")
    indexes = inspector.get_indexes("public_opportunities")
    identity = next((index for index in indexes if index["name"] == "uq_public_opportunities_identity"), None)
    if not identity or not identity["unique"] or tuple(identity["column_names"]) != ("source_key", "external_key", "official_url"):
        raise RuntimeError("Neon public catalog lacks the unique source/external identity constraint")
    fks = inspector.get_foreign_keys("public_opportunities")
    if fks:
        raise RuntimeError("Public catalog must not reference or expose candidate-owned rows")
    if inspector.get_check_constraints("public_opportunities"):
        raise RuntimeError("Unexpected CHECK constraints on the public catalog")
    if engine.dialect.name == "sqlite":
        with engine.connect() as connection:
            triggers = connection.execute(text(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='public_opportunities'"
            )).scalars().all()
        if triggers:
            raise RuntimeError("Unexpected triggers on the public catalog")
    if "owner_user_id" in columns or any("owner_user_id" in index.get("column_names", []) for index in indexes):
        raise RuntimeError("Public catalog must not have candidate ownership columns")
    if engine.dialect.name == "postgresql":
        with engine.connect() as connection:
            can_read, can_insert, can_update = connection.execute(text(
                "SELECT has_table_privilege(current_user, 'public_opportunities', 'SELECT'), "
                "has_table_privilege(current_user, 'public_opportunities', 'INSERT'), "
                "has_table_privilege(current_user, 'public_opportunities', 'UPDATE')"
            )).one()
            triggers = connection.execute(text(
                "SELECT tgname FROM pg_trigger "
                "WHERE tgrelid = to_regclass('public_opportunities') AND NOT tgisinternal"
            )).scalars().all()
        if not (can_read and can_insert and can_update):
            raise RuntimeError("Neon role lacks SELECT/INSERT/UPDATE on the public catalog")
        if triggers:
            raise RuntimeError("Unexpected triggers on the public catalog")
    return {"table": "public_opportunities", "columns": len(columns), "identity_unique": True, "foreign_keys": 0}


def import_public_opportunities(db: Session, payload: dict[str, Any]) -> dict[str, int]:
    if payload.get("schema_version") != EXPORT_SCHEMA_VERSION:
        raise ValueError("Unsupported public catalog export version")
    rows = payload.get("opportunities")
    if not isinstance(rows, list) or payload.get("count") != len(rows):
        raise ValueError("Public catalog count does not match its payload")
    if db.bind is None or db.bind.dialect.name not in {"postgresql", "sqlite"}:
        raise RuntimeError("Public catalog import supports PostgreSQL and SQLite only")
    validate_public_catalog_schema(db.bind)

    inserted = updated = unchanged = 0
    transaction = db.begin_nested() if db.in_transaction() else db.begin()
    with transaction:
        for raw in rows:
            if not isinstance(raw, dict) or set(raw) != PUBLIC_FIELDS:
                raise ValueError("Public opportunity contains fields outside the allowlist")
            row = dict(raw)
            posted = date.fromisoformat(row["posted_date"]) if row["posted_date"] else None
            deadline = date.fromisoformat(row["deadline"]) if row["deadline"] else None
            checked = datetime.fromisoformat(row["evidence_checked_at"]) if row["evidence_checked_at"] else None
            if checked is not None:
                checked = checked.replace(tzinfo=timezone.utc) if checked.tzinfo is None else checked.astimezone(timezone.utc)
            public_urls = [urlparse(row[field]) for field in ("official_url", "evidence_url")]
            serialized = json.dumps(row, ensure_ascii=False)
            if (
                any(
                    parsed.scheme != "https"
                    or not parsed.netloc
                    or parsed.username
                    or parsed.password
                    or any(key.casefold() in _SENSITIVE_QUERY_KEYS for key, _ in parse_qsl(parsed.query))
                    for parsed in public_urls
                )
                or _PRIVATE_MARKERS.search(serialized)
                or _PRIVATE_SOURCE.search(row["source_key"])
                or _EMAIL.search(serialized)
                or _PHONE.search(serialized)
                or (row["status"].casefold() in {"open", "closed", "active", "expired"} and not (checked and row["evidence_source"]))
            ):
                raise ValueError("Public opportunity failed URL or privacy checks")
            if public_payload_hash(row) != row["payload_hash"]:
                raise ValueError("Public opportunity payload hash mismatch")
            values = dict(row, posted_date=posted, deadline=deadline, evidence_checked_at=checked)
            table = PublicOpportunity.__table__
            dialect = db.bind.dialect.name
            statement = (pg_insert(table) if dialect == "postgresql" else sqlite_insert(table)).values(**values)
            update_values = {key: statement.excluded[key] for key in PUBLIC_FIELDS if key not in {"source_key", "external_key"}}
            statement = statement.on_conflict_do_update(
                index_elements=[table.c.source_key, table.c.external_key, table.c.official_url],
                set_=update_values,
                where=and_(
                    table.c.payload_hash != statement.excluded.payload_hash,
                    or_(
                        table.c.evidence_checked_at.is_(None),
                        and_(
                            statement.excluded.evidence_checked_at.is_not(None),
                            statement.excluded.evidence_checked_at >= table.c.evidence_checked_at,
                        ),
                    ),
                ),
            )
            result = db.execute(statement)
            if result.rowcount == 1:
                existed = db.scalar(select(PublicOpportunity.id).where(
                    PublicOpportunity.source_key == values["source_key"],
                    PublicOpportunity.external_key == values["external_key"],
                    PublicOpportunity.payload_hash == values["payload_hash"],
                ))
                # Portable inserted/updated distinction is informational only;
                # the unique key and payload hash define idempotence.
                inserted += int(bool(existed))
            else:
                unchanged += 1
    count = db.scalar(select(__import__("sqlalchemy").func.count()).select_from(PublicOpportunity)) or 0
    return {"received": len(rows), "inserted_or_updated": inserted, "unchanged": unchanged, "total": count}
