"""Enqueue and process durable public opportunity scoring jobs."""
from __future__ import annotations

import argparse
import json

from app.db.session import SessionLocal
from app.services.public_opportunity_evaluations import enqueue_all_owners, process_evaluation_batch


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, default=100)
    parser.add_argument("--max-batches", type=int, default=10)
    parser.add_argument("--enqueue-max-jobs", type=int, default=500)
    parser.add_argument("--no-enqueue", action="store_true", help="Process only already queued work")
    args = parser.parse_args()
    if not 1 <= args.batch_size <= 1000 or not 1 <= args.max_batches <= 1000 or not 1 <= args.enqueue_max_jobs <= 20000:
        parser.error("batch-size and max-batches must be between 1 and 1000; enqueue-max-jobs must be between 1 and 20000")

    totals = {"owners": 0, "stale": 0, "queued": 0, "claimed": 0, "completed": 0, "retried": 0, "failed": 0}
    with SessionLocal() as db:
        if db.bind is None or db.bind.dialect.name != "postgresql":
            raise RuntimeError("Persistent opportunity evaluation processing requires PostgreSQL")
        if not args.no_enqueue:
            totals.update(enqueue_all_owners(db, max_jobs=args.enqueue_max_jobs))
            db.commit()
        for _ in range(args.max_batches):
            result = process_evaluation_batch(db, batch_size=args.batch_size)
            for key in ("claimed", "completed", "retried", "failed"):
                totals[key] += result[key]
            if result["claimed"] == 0:
                break
    print(json.dumps(totals, sort_keys=True))
    return 1 if totals["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
