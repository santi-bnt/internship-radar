from fastapi.testclient import TestClient

from app.db.session import SessionLocal, engine
from app.main import app
from app.models import PublicOpportunity, PublicOpportunityTracking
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

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["company"] == "Public Example"
    assert shared.status_code == 200
    assert shared.json()["total"] >= 1
    assert "owner_user_id" not in response.text
    assert "payload_hash" not in response.text
    existing_items = existing_page.json()
    shared_item = next(item for item in existing_items if item["program"] == "Research Intern" and item["organization"] == "Public Example")
    assert shared_item["country"] == "Mexico" and shared_item["city"] == "Guadalajara"
    assert shared_item["id"] == -row.id

    with TestClient(app, headers=security_headers()) as owner:
        saved = owner.post(f"/api/opportunities/{shared_item['id']}/favorite", json={"favorite": True})
    with TestClient(app, headers=security_headers(JOSHUA_EMAIL, subject=JOSHUA_USER_ID)) as second_user:
        unchanged = second_user.get("/api/opportunities")
    assert saved.status_code == 200 and saved.json()["favorite"] is True
    other_shared = next(item for item in unchanged.json() if item["program"] == "Research Intern" and item["organization"] == "Public Example")
    assert other_shared["favorite"] is False
