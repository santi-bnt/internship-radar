"""Enqueue and process bounded durable verification of the public catalog."""
from __future__ import annotations

import argparse
import asyncio
import json

from app.db.production_guard import require_production_catalog_database
from app.db.session import SessionLocal, engine
from app.services.public_opportunity_revalidation import (
    enqueue_public_revalidations,
    process_public_revalidation_batch,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enqueue-limit", type=int, default=500)
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--max-batches", type=int, default=5)
    args = parser.parse_args()
    if not 1 <= args.enqueue_limit <= 10_000:
        parser.error("enqueue-limit must be between 1 and 10000")
    if not 1 <= args.batch_size <= 100 or not 1 <= args.max_batches <= 100:
        parser.error("batch-size and max-batches must be between 1 and 100")

    require_production_catalog_database(engine)
    totals = {
        "queued_or_reset": 0,
        "new_rows": 0,
        "changed_rows": 0,
        "retry_cycles_reset": 0,
        "claimed": 0,
        "verified_open": 0,
        "verified_terminal": 0,
        "unknown": 0,
        "failed": 0,
    }
    with SessionLocal() as db:
        enqueued = enqueue_public_revalidations(db, limit=args.enqueue_limit)
        db.commit()
        totals.update(enqueued)
        for _ in range(args.max_batches):
            result = asyncio.run(process_public_revalidation_batch(db, batch_size=args.batch_size))
            for key in ("claimed", "verified_open", "verified_terminal", "unknown", "failed"):
                totals[key] += result[key]
            if result["claimed"] == 0:
                break
    print(json.dumps(totals, sort_keys=True))
    return 1 if totals["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
