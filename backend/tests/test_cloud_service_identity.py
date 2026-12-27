from __future__ import annotations

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.service_identity import AUTOMATION_SERVICE_USER_ID
from app.db.session import Base
from app.models import AuthorizedAccount, PublicOpportunityEvaluationJob, UserProfile
from app.security import identity
from app.services.automation_identity import ensure_automation_identity
from app.services.public_opportunity_evaluations import enqueue_owner_evaluations
from conftest import security_headers


@pytest.fixture
def engine():
    value = create_engine("sqlite://")
    Base.metadata.create_all(value)
    try:
        yield value
    finally:
        value.dispose()


def test_reserved_service_identity_is_rejected_even_with_a_valid_hmac(monkeypatch):
    monkeypatch.setattr(settings, "primary_user_id", "human-primary")
    monkeypatch.setattr(settings, "user_identity_signing_secret", "test-user-identity-signing-secret")
    monkeypatch.setattr(
        identity,
        "INDEPENDENT_CANDIDATE_IDS",
        {"service@example.com": AUTOMATION_SERVICE_USER_ID},
    )
    headers = security_headers(
        "service@example.com",
        subject=AUTOMATION_SERVICE_USER_ID,
    )

    with pytest.raises(identity.IdentityValidationError, match="not authorized"):
        identity.validate_user_identity(headers["x-user-identity"])


def test_identity_bootstrap_does_not_need_primary_owner_or_automation_secret(engine, monkeypatch):
    monkeypatch.setattr(settings, "primary_user_id", "")
    monkeypatch.setattr(settings, "automation_user_id", "")
    with Session(engine) as db:
        result = ensure_automation_identity(db)
        assert result["profile_created"] == 1
        profile = db.scalar(select(UserProfile).where(
            UserProfile.owner_user_id == AUTOMATION_SERVICE_USER_ID,
        ))
        assert profile is not None and profile.onboarding_status == "SERVICE_ACCOUNT"
        assert enqueue_owner_evaluations(db, AUTOMATION_SERVICE_USER_ID) == {"stale": 0, "queued": 0}
        assert db.scalar(select(PublicOpportunityEvaluationJob.id).where(
            PublicOpportunityEvaluationJob.owner_user_id == AUTOMATION_SERVICE_USER_ID,
        )) is None


def test_reserved_identity_collision_fails_closed(engine, monkeypatch):
    monkeypatch.setattr(settings, "automation_user_id", "")
    with Session(engine) as db:
        db.add(UserProfile(
            owner_user_id=AUTOMATION_SERVICE_USER_ID,
            full_name="Human fixture",
            degree="Engineering",
            university="Fixture University",
            graduation_year=2028,
            gpa=3.1,
            nationality="Synthetic",
        ))
        db.commit()
        with pytest.raises(RuntimeError, match="occupied by a non-service profile"):
            ensure_automation_identity(db)


def test_reserved_identity_rejects_existing_authorized_account_collision(engine, monkeypatch):
    monkeypatch.setattr(settings, "automation_user_id", "")
    with Session(engine) as db:
        db.add(AuthorizedAccount(
            user_id=AUTOMATION_SERVICE_USER_ID,
            email="synthetic-human@example.test",
            provider="fixture",
            is_active=True,
        ))
        db.commit()
        with pytest.raises(RuntimeError, match="collides with a human account"):
            ensure_automation_identity(db)
