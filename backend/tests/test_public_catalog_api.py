import json
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.db.session import SessionLocal, engine
from app.main import app
from app.models import PublicOpportunity, PublicOpportunityTracking
from app.schemas.opportunities import OpportunityInput
from app.services.public_opportunity_catalog import import_public_opportunities
from app.security.identity import JOSHUA_EMAIL, JOSHUA_USER_ID
from conftest import security_headers


def test_public_catalog_is_authenticated_shared_and_filterable():
    PublicOpportunity.__table__.create(engine, checkfirst=True)
    PublicOpportunityTracking.__table__.create(engine, checkfirst=True)
    with SessionLocal() as db:
        row = PublicOpportunity(
            source_key="API test feed",
            external_key="public-api-test-1",
            company="Public Example",
            title="Research Intern",
            description="Public description only",
            location="Guadalajara",
            country="Mexico",
            category="research",
            official_url="https://example.org/research/1",
            status="unknown",
            evidence_source="Official board",
            evidence_url="https://example.org/research/1",
            payload_hash="d" * 64,
        )
        db.add(row)
        db.commit()

    with TestClient(app) as client:
        assert client.get("/api/public-opportunities").status_code == 401
    with TestClient(app, headers=security_headers()) as owner:
        response = owner.get("/api/public-opportunities?category=research&country=Mexico&q=Guadalajara")
    with TestClient(app, headers=security_headers(JOSHUA_EMAIL, subject=JOSHUA_USER_ID)) as second_user:
        shared = second_user.get("/api/public-opportunities?category=research")
        existing_page = second_user.get("/api/opportunities")
        summary = second_user.get("/api/stats")

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["company"] == "Public Example"
    assert shared.status_code == 200
    assert shared.json()["total"] >= 1
    assert summary.status_code == 200
    assert "owner_user_id" not in response.text
    assert "payload_hash" not in response.text
    existing_items = existing_page.json()
    shared_item = next(item for item in existing_items if item["program"] == "Research Intern" and item["organization"] == "Public Example")
    assert shared_item["country"] == "Mexico" and shared_item["city"] == "Guadalajara"
    assert shared_item["id"] == -row.id
    summary_catalog = summary.json()["opportunity_catalog"]
    assert summary_catalog["total_unique"] == len(existing_items)
    assert summary_catalog["by_country"]["Mexico"] >= 1
    assert summary_catalog["by_category"]["Research"] >= 1
    assert summary_catalog["public_verified_open"] == 0
    assert summary_catalog["public_unknown_status_or_evidence"] >= 1

    with TestClient(app, headers=security_headers()) as owner:
        saved = owner.post(f"/api/opportunities/{shared_item['id']}/favorite", json={"favorite": True})
        saved_value = saved.json()
        assessment = {field: saved_value[field] for field in OpportunityInput.model_fields if field in saved_value}
        assessment["notes"] = "owner-only catalog note"
        updated = owner.put(f"/api/opportunities/{shared_item['id']}", json=assessment)
    with TestClient(app, headers=security_headers(JOSHUA_EMAIL, subject=JOSHUA_USER_ID)) as second_user:
        unchanged = second_user.get("/api/opportunities")
    assert saved.status_code == 200 and saved.json()["favorite"] is True
    assert updated.status_code == 200 and updated.json()["notes"] == "owner-only catalog note"
    other_shared = next(item for item in unchanged.json() if item["program"] == "Research Intern" and item["organization"] == "Public Example")
    assert other_shared["favorite"] is False and other_shared["notes"] == ""

    with TestClient(app, headers=security_headers()) as owner:
        applications_before = owner.get("/api/applications").json()
        materialized = owner.post(f"/api/opportunities/{shared_item['id']}/materialize")
        repeated = owner.post(f"/api/opportunities/{shared_item['id']}/materialize")
        job = owner.get(f"/api/jobs/{materialized.json()['job_id']}") if materialized.status_code == 200 else None
        applications_after = owner.get("/api/applications").json()
        after_materialize = owner.get("/api/opportunities").json()
    assert materialized.status_code == 200 and repeated.status_code == 200
    assert repeated.json()["job_id"] == materialized.json()["job_id"]
    assert job is not None and job.status_code == 200
    assert len(applications_after) == len(applications_before)
    assert sum(item["official_url"] == shared_item["official_url"] for item in after_materialize) == 1


def test_opportunities_http_page_uses_unified_catalog_and_geographic_filters():
    PublicOpportunity.__table__.create(engine, checkfirst=True)
    PublicOpportunityTracking.__table__.create(engine, checkfirst=True)
    catalog = json.loads((Path(__file__).parents[1] / "public_opportunities.json").read_text(encoding="utf-8"))
    with SessionLocal() as db:
        db.execute(delete(PublicOpportunityTracking))
        db.execute(delete(PublicOpportunity))
        import_public_opportunities(db, catalog)
        db.commit()

    with TestClient(app, headers=security_headers()) as client:
        expected = {"Mexico": 44, "United States": 356, "Canada": 291}
        summary = client.get("/api/stats").json()["opportunity_catalog"]
        for country, count in expected.items():
            response = client.get("/api/opportunities/page", params={"country": country, "page_size": 10})
            assert response.status_code == 200
            assert response.json()["total"] >= count
            assert response.json()["total"] == summary["by_country"][country]
            assert len(response.json()["items"]) == 10
        guadalajara = client.get("/api/opportunities/page", params={"q": "Guadalajara", "country": "Mexico"})
        zmg = client.get("/api/opportunities/page", params={"country": "Mexico", "metro_area": "Guadalajara ZMG", "page_size": 50})
        assert guadalajara.status_code == 200
        assert guadalajara.json()["total"] >= 22
        assert all(item["country"] == "Mexico" for item in guadalajara.json()["items"])
        assert zmg.status_code == 200 and zmg.json()["total"] == summary["guadalajara_zmg"]
        assert zmg.json()["total"] >= 22
        assert all(item["country"] == "Mexico" for item in zmg.json()["items"])
        research = client.get("/api/opportunities/page", params={"program_type": "Research Internship"})
        industry = client.get("/api/opportunities/page", params={"program_type": "Industry Internship"})
        other = client.get("/api/opportunities/page", params={"country": "Other"})
        assert research.status_code == industry.status_code == 200
        assert research.json()["total"] > 0 and industry.json()["total"] > 0
        assert all(item["program_type"] == "Research Internship" for item in research.json()["items"])
        assert other.status_code == 200 and other.json()["total"] > 0
        assert all(item["country"] not in {"Mexico", "United States", "Canada"} for item in other.json()["items"])
        assert client.get("/api/opportunities/page", params={"page": 0}).status_code == 422
