"""Independently audit an exported catalog before it is committed or imported."""
import argparse
from collections import Counter
import json
import re
from pathlib import Path
from urllib.parse import urlparse

from app.services.public_opportunity_catalog import PUBLIC_FIELDS, public_payload_hash

PRIVATE = re.compile(
    r"(?i)santiago benavent|santi-bnt|candidate@example\.com|resume_email|"
    r"notification_email|primary-user|auth[_ -]?token|password\s*:|"
    r"api[_ -]?key\s*:|\bskills_json\b|\bprojects_json\b"
)
PRIVATE_SOURCE = re.compile(r"(?i)(candidate[_ -]?(?:recruiter|reference|contact)|linkedin[_ -]?candidate)")
EMAIL = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
PHONE = re.compile(r"(?<!\w)(?:(?:\+|00)\d{1,3}[ .()-]?)?\(?\d{2,4}\)?[ .-]\d{3,4}[ .-]\d{3,4}(?!\w)")


def audit(path: Path) -> dict[str, object]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if set(payload) != {"schema_version", "count", "source_rows", "deduplicated_count", "excluded_count", "excluded_reasons", "opportunities"}:
        raise ValueError("Unexpected export envelope fields")
    rows = payload["opportunities"]
    if payload["schema_version"] != 1 or payload["count"] != len(rows):
        raise ValueError("Export schema version or count mismatch")
    identities: set[tuple[str, str, str]] = set()
    categories: Counter[str] = Counter()
    countries: Counter[str] = Counter()
    sources: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    for row in rows:
        if set(row) != PUBLIC_FIELDS:
            raise ValueError("Unexpected opportunity fields")
        identity = (
            row["source_key"].casefold(),
            row["external_key"].casefold(),
            row["official_url"].casefold().rstrip("/"),
        )
        if identity in identities:
            raise ValueError("Duplicate source/external identity")
        identities.add(identity)
        parsed_urls = [urlparse(row[field]) for field in ("official_url", "evidence_url")]
        if any(parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password for parsed in parsed_urls):
            raise ValueError("Unsafe public URL")
        encoded = json.dumps(row, ensure_ascii=False)
        if PRIVATE.search(encoded) or PRIVATE_SOURCE.search(row["source_key"]) or EMAIL.search(encoded) or PHONE.search(encoded):
            raise ValueError("Private marker or contact data remains in the public catalog")
        if row["status"].casefold() in {"open", "closed", "active", "expired"} and not (row["evidence_checked_at"] and row["evidence_source"]):
            raise ValueError("Opportunity status was promoted without public verification evidence")
        if public_payload_hash(row) != row["payload_hash"]:
            raise ValueError("Public payload hash mismatch")
        categories[row["category"]] += 1
        countries[row["country"] or "Unknown"] += 1
        sources[row["source_key"]] += 1
        statuses[row["status"]] += 1
    return {
        "count": len(rows),
        "source_rows": payload["source_rows"],
        "deduplicated_count": payload["deduplicated_count"],
        "excluded_count": payload["excluded_count"],
        "categories": dict(sorted(categories.items())),
        "countries": dict(sorted(countries.items())),
        "sources": dict(sorted(sources.items())),
        "statuses": dict(sorted(statuses.items())),
        "private_data_detected": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(args.catalog), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
