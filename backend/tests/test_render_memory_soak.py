from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete, select

from app.core.config import settings
from app.db.init_db import init_db
from app.db.session import SessionLocal
from app.main import app
from app.models import AuthorizedAccount
from app.security import identity
from scripts import render_memory_soak as soak


def _payload(token: str) -> dict:
    encoded = token.split(".", 1)[0]
    encoded += "=" * (-len(encoded) % 4)
    return json.loads(base64.urlsafe_b64decode(encoded).decode("utf-8"))


def test_soak_identities_reach_protected_routes_and_bad_credentials_stay_rejected(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "local_development_mode", False)
    monkeypatch.setattr(settings, "app_access_enabled", True)
    monkeypatch.setattr(settings, "public_demo_mode", False)
    monkeypatch.setattr(settings, "internal_api_secret", soak.TEST_INTERNAL_SECRET)
    monkeypatch.setattr(settings, "user_identity_signing_secret", soak.TEST_SECRET)
    monkeypatch.setattr(settings, "primary_user_id", soak.OWNER_A)
    monkeypatch.setattr(settings, "authorized_user_emails", f"{soak.EMAIL_A},{soak.EMAIL_B}")
    monkeypatch.setattr(settings, "candidate_account_ids", json.dumps({soak.EMAIL_B: soak.OWNER_B}))
    monkeypatch.setattr(
        identity,
        "INDEPENDENT_CANDIDATE_IDS",
        {soak.EMAIL_B: soak.OWNER_B},
    )

    init_db()
    with SessionLocal() as db:
        for owner, email in ((soak.OWNER_A, soak.EMAIL_A), (soak.OWNER_B, soak.EMAIL_B)):
            account = db.scalar(select(AuthorizedAccount).where(
                AuthorizedAccount.provider == "google",
                AuthorizedAccount.email == email,
            ))
            if account is None:
                account = AuthorizedAccount(user_id=owner, email=email, provider="google", is_active=True)
                db.add(account)
            else:
                account.user_id = owner
                account.is_active = True
        db.commit()

    monkeypatch.setattr(soak, "TEST_TOKEN_TTL_SECONDS", 600)
    legacy_headers = soak.identity_headers(soak.EMAIL_A, soak.OWNER_A)
    with pytest.raises(identity.IdentityValidationError, match="lifetime is too long"):
        identity.validate_user_identity(legacy_headers["x-user-identity"])
    monkeypatch.setattr(soak, "TEST_TOKEN_TTL_SECONDS", 90)

    headers_a = soak.identity_headers(soak.EMAIL_A, soak.OWNER_A)
    headers_b = soak.identity_headers(soak.EMAIL_B, soak.OWNER_B)
    for headers, expected_owner in ((headers_a, soak.OWNER_A), (headers_b, soak.OWNER_B)):
        claims = identity.validate_user_identity(headers["x-user-identity"])
        payload = _payload(headers["x-user-identity"])
        assert claims.primary_user_id == expected_owner
        assert payload["exp"] - payload["iat"] <= identity.MAX_TOKEN_LIFETIME_SECONDS
        assert headers["x-internal-api-secret"] == soak.TEST_INTERNAL_SECRET

    with TestClient(app) as client:
        for headers in (headers_a, headers_b):
            assert client.get("/api/stats", headers=headers).status_code == 200
            assert client.get("/api/opportunities/page", headers=headers).status_code == 200

        assert client.get("/api/stats").status_code == 401
        wrong_internal = dict(headers_a, **{"x-internal-api-secret": "incorrect-internal-secret"})
        assert client.get("/api/stats", headers=wrong_internal).status_code == 401
        wrong_identity = dict(headers_a)
        token = wrong_identity["x-user-identity"]
        replacement = "A" if token[-1] != "A" else "B"
        wrong_identity["x-user-identity"] = token[:-1] + replacement
        assert client.get("/api/opportunities/page", headers=wrong_identity).status_code == 401

    with SessionLocal() as db:
        db.execute(delete(AuthorizedAccount).where(
            AuthorizedAccount.email.in_((soak.EMAIL_A, soak.EMAIL_B)),
            AuthorizedAccount.user_id.in_((soak.OWNER_A, soak.OWNER_B)),
        ))
        db.commit()


def test_soak_writes_partial_json_report_and_cleans_container_on_failure(monkeypatch):
    class UnauthorizedResponse:
        status_code = 401
        headers = {"x-request-id": "synthetic-request-id"}

    commands = []
    monkeypatch.setattr(soak, "seed_database", lambda _size: {"total": 1412})
    monkeypatch.setattr(soak, "start_backend", lambda _image: None)
    monkeypatch.setattr(soak, "request", lambda *_args, **_kwargs: (UnauthorizedResponse(), 0.01))
    monkeypatch.setattr(soak, "memory_mib", lambda: 123.4)
    monkeypatch.setattr(soak, "container_peak_mib", lambda: 150.0)
    monkeypatch.setattr(soak, "run", lambda command, **kwargs: commands.append(command) or "")

    with TemporaryDirectory(prefix="ir-memory-soak-") as directory:
        report_path = Path(directory) / "nested" / "memory-soak-results.json"
        monkeypatch.setattr(sys, "argv", [
            "render_memory_soak.py",
            "--image", "synthetic-test-image",
            "--sizes", "1412",
            "--report", str(report_path),
        ])

        assert soak.main() == 1
        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["status"] == "failed"
        assert report["phase"] == "scale:1412"
        assert report["failed_request"] == {
            "route": "/api/stats",
            "status": 401,
            "request_id": "synthetic-request-id",
        }
        assert report["error"]["type"] == "RuntimeError"
        assert "Isolated stats request failed with 401." in report["error"]["message"]
        assert report["last_measurement"]["container_current_mib"] == 123.4
        assert report["last_measurement"]["container_peak_mib"] == 150.0
        assert report["cleanup"]["container_removed"] is True
        assert commands[-1][:3] == ["docker", "rm", "-f"]


def test_soak_failure_messages_redact_secrets_and_email_addresses():
    message = soak.safe_error(RuntimeError(
        f"{soak.TEST_SECRET} {soak.TEST_INTERNAL_SECRET} {soak.EMAIL_A} "
        "postgresql+psycopg://user:password@localhost/db"
    ))["message"]
    assert soak.TEST_SECRET not in message
    assert soak.TEST_INTERNAL_SECRET not in message
    assert soak.EMAIL_A not in message
    assert "password" not in message
