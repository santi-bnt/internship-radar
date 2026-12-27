"""Publish allowlisted opportunity fields from the dedicated automation owner."""
import json

from app.core.config import settings
from app.db.session import SessionLocal
from app.db.production_guard import require_production_catalog_database
from app.services.public_opportunity_catalog import export_public_opportunities, import_public_opportunities


def main() -> int:
    from app.db.session import engine
    require_production_catalog_database(engine)
    owner_id = settings.effective_automation_user_id
    if not owner_id or not settings.primary_user_id.strip() or owner_id == settings.primary_user_id.strip():
        raise SystemExit("A distinct AUTOMATION_USER_ID and PRIMARY_USER_ID deny-list are required")
    with SessionLocal() as db:
        db.info["owner_user_id"] = owner_id
        payload = export_public_opportunities(
            db, owner_user_id=owner_id, enforce_automation_scope=True,
        )
        db.commit()  # End the read transaction before the import transaction.
        result = import_public_opportunities(db, payload, deduplicate_cross_source=True)
    print(json.dumps({
        "automation_owner_rows": payload["source_rows"],
        "public_candidates": payload["count"],
        "excluded": payload["excluded_count"],
        "catalog": result,
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
