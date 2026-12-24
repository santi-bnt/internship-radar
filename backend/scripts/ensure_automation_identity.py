"""Create a neutral automation profile and public source config without init_db."""
from sqlalchemy import select

from app.db.session import SessionLocal, engine
from app.models import CompanySource, TargetCompany, UserProfile
from app.services.automation_identity import ensure_automation_identity
from app.services.public_opportunity_catalog import validate_public_catalog_schema
from app.db.startup import verify_migrated_database_for_automation
from app.core.config import settings
from app.db.production_guard import require_production_catalog_database


def main() -> int:
    require_production_catalog_database(engine)
    verify_migrated_database_for_automation()
    validate_public_catalog_schema(engine)
    with SessionLocal() as db:
        result = ensure_automation_identity(db)
        db.info["owner_user_id"] = settings.effective_automation_user_id
        profile = db.scalar(select(UserProfile.id).where(UserProfile.owner_user_id == settings.effective_automation_user_id).limit(1))
        sources = db.scalar(select(__import__("sqlalchemy").func.count()).select_from(CompanySource).where(CompanySource.enabled.is_(True))) or 0
        targets = db.scalar(select(__import__("sqlalchemy").func.count()).select_from(TargetCompany).where(TargetCompany.enabled.is_(True))) or 0
    if profile is None or sources == 0:
        raise SystemExit("Automation profile/source bootstrap did not complete")
    print({**result, "profile_present": True, "enabled_sources": sources, "enabled_targets": targets})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
