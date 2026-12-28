"""Exercise real authenticated opportunity endpoints against isolated PostgreSQL."""

import os
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import Base, get_db
from app.main import app
from app.models import (
    PublicOpportunity,
    PublicOpportunityEvaluation,
    PublicOpportunityEvaluationJob,
    PublicOpportunityTracking,
)
from app.security.identity import JOSHUA_EMAIL, JOSHUA_USER_ID
from app.services.public_opportunity_evaluations import ALGORITHM_VERSION, profile_version
from conftest import security_headers


DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL,
    reason="requires TEST_DATABASE_URL; GitHub Actions supplies isolated PostgreSQL",
)


def test_authenticated_dashboard_and_opportunities_share_geography_scoring_and_priority():
    engine = create_engine(DATABASE_URL)
    Base.metadata.create_all(engine)
    owner = settings.effective_primary_user_id
    second_owner = JOSHUA_USER_ID
    source_key = "priority-geography-http-test"
    now = datetime.now(timezone.utc)
    previous_override = app.dependency_overrides.get(get_db)

    def override_get_db():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        with Session(engine) as db:
            old_ids = select(PublicOpportunity.id).where(PublicOpportunity.source_key == source_key)
            db.execute(delete(PublicOpportunityEvaluationJob).where(PublicOpportunityEvaluationJob.public_opportunity_id.in_(old_ids)))
            db.execute(delete(PublicOpportunityEvaluation).where(PublicOpportunityEvaluation.public_opportunity_id.in_(old_ids)))
            db.execute(delete(PublicOpportunityTracking).where(PublicOpportunityTracking.public_opportunity_id.in_(old_ids)))
            db.execute(delete(PublicOpportunity).where(PublicOpportunity.source_key == source_key))

            fixtures = [
                # title, location, country, category, score, eligibility, publication, deadline
                ("Guadalajara research", "Guadalajara, Jalisco, Mexico", "Mexico", "research", 92, "ELIGIBLE", "open", None),
                ("Zapopan industry", "Zapopan, Jalisco, Mexico", "Mexico", "job", 75, "UNKNOWN", "open", None),
                ("Puerto Vallarta industry", "Puerto Vallarta, Jalisco, Mexico", "Mexico", "job", 88, "NOT_ELIGIBLE", "open", None),
                ("Monterrey pending", "Monterrey, Nuevo León, Mexico", "Mexico", "job", None, None, "unknown", None),
                ("Austin industry", "Austin, Texas, United States", "United States", "job", 95, "ELIGIBLE", "open", None),
                ("Seattle closed", "Seattle, Washington, United States", "United States", "job", 100, "ELIGIBLE", "closed", None),
                ("Toronto industry", "Toronto, Ontario, Canada", "Canada", "job", 82, "ELIGIBLE", "open", None),
                ("Montreal expired", "Montreal, Quebec, Canada", "Canada", "job", 99, "ELIGIBLE", "open", date.today() - timedelta(days=1)),
            ]
            rows: list[PublicOpportunity] = []
            for index, (title, location, country, category, score, eligibility, status, deadline) in enumerate(fixtures):
                row = PublicOpportunity(
                    source_key=source_key,
                    external_key=f"listing-{index}",
                    company="Synthetic Research Lab" if category == "research" else "Synthetic Systems",
                    title=title,
                    description="Public synthetic test fixture",
                    location=location,
                    country=country,
                    category=category,
                    official_url=f"https://example.org/{source_key}/{index}",
                    status=status,
                    evidence_source="Official synthetic test fixture" if status == "open" else "",
                    evidence_url=f"https://example.org/{source_key}/{index}",
                    evidence_checked_at=now if status == "open" else None,
                    deadline=deadline,
                    payload_hash=f"{index:064x}",
                )
                rows.append(row)
                db.add(row)
            db.flush()

            profile_hash = profile_version(None, None)
            for index, row in enumerate(rows):
                score = fixtures[index][4]
                eligibility = fixtures[index][5]
                if score is None:
                    continue
                for evaluation_owner, evaluation_score in (
                    (owner, score),
                    (second_owner, max(0, 100 - score) if index == 0 else score),
                ):
                    db.add(PublicOpportunityEvaluation(
                        owner_user_id=evaluation_owner,
                        public_opportunity_id=row.id,
                        profile_version=profile_hash,
                        opportunity_version=row.payload_hash,
                        algorithm_version=ALGORITHM_VERSION,
                        score=evaluation_score,
                        eligibility_status=eligibility,
                        recommendation="Review",
                        result={
                            "score": evaluation_score,
                            "eligibility_status": eligibility,
                            "recommendation": "Review",
                            "reasons": [],
                            "matched_skills": [],
                            "missing_required_skills": [],
                            "calculation_status": "ready",
                        },
                        evaluated_at=now,
                        valid_until=now + timedelta(days=1),
                    ))

            # Personal favorite state is intentionally different for each user.
            db.add(PublicOpportunityTracking(
                owner_user_id=owner, public_opportunity_id=rows[0].id, details={"favorite": True},
            ))
            db.add(PublicOpportunityTracking(
                owner_user_id=second_owner, public_opportunity_id=rows[4].id, details={"favorite": True},
            ))
            db.commit()

        with TestClient(app, headers=security_headers()) as client:
            dashboard = client.get("/api/stats")
            all_rows = client.get("/api/opportunities/page", params={"page_size": 20})
            mexico = client.get("/api/opportunities/page", params={"country": "Mexico", "page_size": 20})
            zmg = client.get("/api/opportunities/page", params={
                "country": "Mexico", "metro_area": "Guadalajara ZMG", "page_size": 20,
            })
            united_states = client.get("/api/opportunities/page", params={"country": "United States", "page_size": 20})
            canada = client.get("/api/opportunities/page", params={"country": "Canada", "page_size": 20})
            combined = client.get("/api/opportunities/page", params={
                "country": "Mexico", "metro_area": "Guadalajara ZMG",
                "program_type": "Research Internship", "min_score": 80, "page_size": 20,
            })
            score_filtered = client.get("/api/opportunities/page", params={
                "country": "Mexico", "min_score": 80, "page_size": 20,
            })
            first_page = client.get("/api/opportunities/page", params={"page": 1, "page_size": 2})
            second_page = client.get("/api/opportunities/page", params={"page": 2, "page_size": 2})
            priority = client.get("/api/opportunities/page", params={"sort": "Priority", "page_size": 20})
            favorites = client.get("/api/opportunities/page", params={"favorite": "true", "page_size": 20})

        with TestClient(app, headers=security_headers(JOSHUA_EMAIL, subject=second_owner)) as second_client:
            second_favorites = second_client.get("/api/opportunities/page", params={"favorite": "true", "page_size": 20})
            second_rows = second_client.get("/api/opportunities/page", params={"country": "Mexico", "page_size": 20})

        assert all(response.status_code == 200 for response in (
            dashboard, all_rows, mexico, zmg, united_states, canada, combined,
            score_filtered, first_page, second_page, priority, favorites,
            second_favorites, second_rows,
        ))
        summary = dashboard.json()["opportunity_catalog"]
        assert summary["by_country"]["Mexico"] == mexico.json()["total"] == 4
        assert summary["guadalajara_zmg"] == zmg.json()["total"] == 2
        assert summary["by_country"]["United States"] == united_states.json()["total"] == 2
        assert summary["by_country"]["Canada"] == canada.json()["total"] == 2
        assert {item["program"] for item in zmg.json()["items"]} == {
            "Guadalajara research", "Zapopan industry",
        }
        assert "Puerto Vallarta industry" in {item["program"] for item in mexico.json()["items"]}
        assert "Puerto Vallarta industry" not in {item["program"] for item in zmg.json()["items"]}
        assert [item["program"] for item in combined.json()["items"]] == ["Guadalajara research"]
        assert {item["program"] for item in score_filtered.json()["items"]} == {
            "Guadalajara research", "Puerto Vallarta industry",
        }

        ranked = all_rows.json()["items"]
        ranked_scores = [item["fit_score"] for item in ranked]
        non_null_scores = [score for score in ranked_scores if score is not None]
        assert non_null_scores == sorted(non_null_scores, reverse=True)
        assert ranked_scores[-1] is None
        assert [item["program"] for item in first_page.json()["items"]] == [item["program"] for item in ranked[:2]]
        assert [item["program"] for item in second_page.json()["items"]] == [item["program"] for item in ranked[2:4]]
        assert set(item["program"] for item in first_page.json()["items"]).isdisjoint(
            item["program"] for item in second_page.json()["items"]
        )

        best_matches = summary["best_matches"]
        assert [item["program"] for item in best_matches] == [item["program"] for item in ranked[:6]]
        priority_names = {item["program"] for item in priority.json()["items"]}
        assert not {"Puerto Vallarta industry", "Seattle closed", "Montreal expired"}.intersection(priority_names)
        assert "Zapopan industry" in priority_names
        zapopan = next(item for item in priority.json()["items"] if item["program"] == "Zapopan industry")
        assert zapopan["profile_evaluation"]["eligibility_status"] == "UNKNOWN"
        assert "Eligibility unknown; review requirements" in zapopan["priority_reasons"]
        assert "Monterrey pending" not in {item["program"] for item in priority.json()["items"]}

        assert [item["program"] for item in favorites.json()["items"]] == ["Guadalajara research"]
        assert [item["program"] for item in second_favorites.json()["items"]] == ["Austin industry"]
        primary_gdl = next(item for item in mexico.json()["items"] if item["program"] == "Guadalajara research")
        secondary_gdl = next(item for item in second_rows.json()["items"] if item["program"] == "Guadalajara research")
        assert primary_gdl["id"] == secondary_gdl["id"]
        assert primary_gdl["fit_score"] == 92
        assert secondary_gdl["fit_score"] == 8
    finally:
        if previous_override is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous_override
        engine.dispose()
