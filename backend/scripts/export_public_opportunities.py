"""Export only allowlisted public opportunity fields from the configured database."""
import argparse
import json
from pathlib import Path

from sqlalchemy.orm import Session

from app.db.session import engine
from app.services.public_opportunity_catalog import export_public_opportunities


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with Session(engine) as db:
        payload = export_public_opportunities(db)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "count": payload["count"],
        "source_rows": payload["source_rows"],
        "deduplicated_count": payload["deduplicated_count"],
        "excluded_count": payload["excluded_count"],
        "excluded_reasons": payload["excluded_reasons"],
        "schema_version": payload["schema_version"],
        "output": str(args.output),
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
