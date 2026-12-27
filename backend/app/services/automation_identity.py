"""Provision a data-minimal service identity from public source registries."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import CompanySource, TargetCompany, UserProfile
from app.services.discovery_orchestration import source_domain, source_group
from app.sources.company_sources import OFFICIAL_COMPANY_SOURCES
from app.sources.community_sources import COMMUNITY_SOURCES


def ensure_automation_identity(db: Session) -> dict[str, int]:
    owner_id = settings.effective_automation_user_id
    personal_id = settings.primary_user_id.strip()
    if not owner_id or not personal_id:
        raise RuntimeError("AUTOMATION_USER_ID and PRIMARY_USER_ID deny-list are required")
    if owner_id == personal_id:
        raise RuntimeError("Automation identity must differ from the personal owner")

    db.info["owner_user_id"] = owner_id
    profile = db.scalar(select(UserProfile).where(UserProfile.owner_user_id == owner_id).limit(1))
    profile_created = 0
    if profile is None:
        profile = UserProfile(
            owner_user_id=owner_id,
            full_name="Internship Radar Automation",
            display_name="Automation",
            degree="Not applicable",
            university="Not applicable",
            graduation_year=2099,
            gpa=0,
            nationality="Not applicable",
            citizenship_country="Not applicable",
            citizenship_status="UNKNOWN",
            skills=[],
            projects=[],
            notification_email="",
            email_notifications=False,
            priority_alerts=False,
            include_remote=True,
            include_hybrid=True,
            include_onsite=True,
            countries_to_search=["Mexico", "United States", "Canada"],
        )
        db.add(profile)
        profile_created = 1
        db.flush()

    definitions: list[dict] = []
    for item in OFFICIAL_COMPANY_SOURCES:
        definition = dict(item)
        definition.update(
            registry_type=(
                "OFFICIAL_ATS"
                if definition["source_type"] in {
                    "greenhouse", "lever", "workday", "smartrecruiters",
                    "oracle_recruiting", "amazon_jobs",
                }
                else "OFFICIAL_COMPANY"
            ),
            priority=90,
            base_priority=90,
            trust_level="PRIMARY",
            refresh_frequency="daily",
            supports_structured_data=definition["source_type"] != "official_careers",
            source_confidence_score=95,
            reference_only=False,
        )
        definitions.append(definition)
    definitions.extend(dict(item) for item in COMMUNITY_SOURCES)

    created_sources = created_targets = 0
    for definition in definitions:
        source_type = str(definition.get("source_type") or "")
        source_identifier = str(definition.get("source_identifier") or "")
        source_url = str(definition.get("source_url") or "")
        if not source_type or not source_identifier or not source_url.startswith("https://"):
            continue
        source = db.scalar(select(CompanySource).where(
            CompanySource.owner_user_id == owner_id,
            CompanySource.source_type == source_type,
            CompanySource.source_identifier == source_identifier,
        ))
        safe_values = {
            key: definition[key]
            for key in (
                "company", "source_type", "source_identifier", "source_url",
                "registry_type", "priority", "base_priority", "trust_level",
                "refresh_frequency", "supports_structured_data",
                "source_confidence_score", "reference_only",
            )
            if key in definition
        }
        if source is None:
            source = CompanySource(owner_user_id=owner_id, enabled=True, **safe_values)
            db.add(source)
            db.flush()
            created_sources += 1
        source.discovery_group = source_group(source)
        source.source_domain = source_domain(source)
        source.geography_scope = "MX_US_CANADA"

        target = db.scalar(select(TargetCompany).where(
            TargetCompany.owner_user_id == owner_id,
            TargetCompany.company_name == source.company,
        ))
        if target is None:
            db.add(TargetCompany(
                owner_user_id=owner_id,
                company_name=source.company,
                category="Public Careers Source",
                priority="high" if source.registry_type in {"OFFICIAL_COMPANY", "OFFICIAL_ATS"} else "medium",
                custom=False,
            ))
            created_targets += 1

    db.commit()
    return {"profile_created": profile_created, "sources_created": created_sources, "targets_created": created_targets}
