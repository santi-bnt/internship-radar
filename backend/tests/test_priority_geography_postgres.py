"""PostgreSQL integration coverage for Dashboard and unified opportunity filters."""

import os
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.session import Base
from app.models import PublicOpportunity
from app.opportunities_api import opportunity_page
from app.services.shared_opportunities import summary_for_owner


DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL.startswith(("postgresql://", "postgresql+")),
    reason="requires the isolated PostgreSQL service configured by GitHub Actions",
)


def test_dashboard_and_opportunity_table_share_mexico_and_zmg_counts():
    engine = create_engine(DATABASE_URL)
    Base.metadata.create_all(engine)
    owner = "priority-geography-postgres-test"
    checked = datetime.now(timezone.utc)
    rows = [
        ("Guadalajara, Jalisco, Mexico", "Mexico"),
        ("Zapopan, Jalisco, Mexico", "Mexico"),
        ("Puerto Vallarta, Jalisco, Mexico", "Mexico"),
        ("Austin, Texas, United States", "United States"),
        ("Toronto, Ontario, Canada", "Canada"),
    ]
    try:
        with Session(engine) as db:
            for index, (location, country) in enumerate(rows):
                db.add(PublicOpportunity(
                    source_key="priority-geography-pg-test",
                    external_key=f"listing-{index}",
                    company="Example Research Lab" if index == 0 else "Example Systems",
                    title=f"Synthetic listing {index}",
                    description="Public test fixture",
                    location=location,
                    country=country,
                    category="research" if index == 0 else "job",
                    official_url=f"https://example.org/priority-geography-pg-test/{index}",
                    status="open",
                    evidence_source="Official synthetic test fixture",
                    evidence_url=f"https://example.org/priority-geography-pg-test/{index}",
                    evidence_checked_at=checked,
                    payload_hash=f"{index:064x}",
                ))
            db.commit()

            dashboard = summary_for_owner(db, owner, existing_jobs=[])
            mexico = opportunity_page(owner=owner, db=db, country="Mexico", page_size=50)
            zmg = opportunity_page(
                owner=owner, db=db, country="Mexico", metro_area="Guadalajara ZMG", page_size=50,
            )
            table = opportunity_page(owner=owner, db=db, sort="Best Match", page_size=50)

            assert dashboard["by_country"]["Mexico"] == mexico["total"] == 3
            assert dashboard["guadalajara_zmg"] == zmg["total"] == 2
            assert {item["program"] for item in zmg["items"]} == {
                "Synthetic listing 0", "Synthetic listing 1",
            }
            assert {item["program"] for item in mexico["items"]} == {
                "Synthetic listing 0", "Synthetic listing 1", "Synthetic listing 2",
            }
            assert table["total"] == 5
            assert {item["country"] for item in table["items"]} == {
                "Mexico", "United States", "Canada",
            }
    finally:
        engine.dispose()
