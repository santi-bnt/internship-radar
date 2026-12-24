"""Validate PostgreSQL schema and idempotently import an allowlisted public catalog."""
import argparse
import json
from pathlib import Path

from sqlalchemy.orm import Session

from app.db.session import engine
from app.db.production_guard import require_production_catalog_database
from app.services.public_opportunity_catalog import import_public_opportunities, validate_public_catalog_schema


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    args = parser.parse_args()
    require_production_catalog_database(engine)
    payload = json.loads(args.catalog.read_text(encoding="utf-8"))
    schema = validate_public_catalog_schema(engine)
    with Session(engine) as db:
        result = import_public_opportunities(db, payload)
    print(json.dumps({"schema": schema, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
