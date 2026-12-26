from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
import pytest
import yaml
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
    monkeypatch.setattr(soak, "start_backend", lambda _image, report=None: None)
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
            "method": "GET",
            "route": "/api/stats",
            "status": 401,
            "timeout_seconds": {"connect": 3.0, "read": 45.0, "write": 15.0, "pool": 3.0},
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


def test_soak_timeout_budgets_distinguish_normal_scoring_and_document_requests():
    assert soak.timeout_for("GET", "/api/applications").read == 15
    assert soak.timeout_for("GET", "/api/stats").read == 45
    assert soak.timeout_for("GET", "/api/opportunities/page?country=Mexico").read == 45
    assert soak.timeout_for("POST", "/api/resume-studio/resumes").read == 90
    assert soak.timeout_for("GET", "/api/generated-resumes/42/pdf").read == 15
    assert soak.selected_sizes("smoke", "1412,5000,10000") == [1412]
    assert soak.selected_sizes("full", "1412,5000,10000") == [1412, 5000, 10000]


def test_tracked_request_records_method_route_timeout_and_completion():
    class Response:
        status_code = 200
        headers = {"x-request-id": "synthetic-request"}

    class Client:
        def request(self, method, url, *, headers, timeout, json):
            assert method == "GET"
            assert url == f"{soak.BASE_URL}/api/stats?ignored=private"
            assert timeout.read == 45
            return Response()

    with TemporaryDirectory(prefix="ir-memory-request-") as directory:
        report_path = Path(directory) / "report.json"
        report = {"report_path": str(report_path), "phase": "scale:1412", "requests": []}
        response, elapsed = soak.request(
            Client(), "/api/stats?ignored=private", {}, report=report
        )

        assert response.status_code == 200
        assert elapsed >= 0
        saved = json.loads(report_path.read_text(encoding="utf-8"))
        assert saved["requests"][0]["route"] == "/api/stats"
        assert saved["requests"][0]["method"] == "GET"
        assert saved["requests"][0]["timeout_seconds"] == {
            "connect": 3.0, "read": 45.0, "write": 15.0, "pool": 3.0
        }
        assert saved["requests"][0]["request_id"] == "synthetic-request"
        assert saved["requests"][0]["status"] == 200
        assert "ignored=private" not in report_path.read_text(encoding="utf-8")


def test_tracked_timeout_persists_failed_endpoint_and_memory(monkeypatch):
    class Client:
        def request(self, *_args, **_kwargs):
            raise soak.httpx.ReadTimeout("sensitive detail omitted")

    monkeypatch.setattr(soak, "memory_mib", lambda: 115.9)
    monkeypatch.setattr(soak, "container_peak_mib", lambda: 129.2)
    with TemporaryDirectory(prefix="ir-memory-timeout-") as directory:
        report_path = Path(directory) / "report.json"
        report = {"report_path": str(report_path), "phase": "scale:1412", "requests": []}

        with pytest.raises(soak.httpx.ReadTimeout):
            soak.request(Client(), "/api/opportunities/page?country=Mexico", {}, report=report)

        saved = json.loads(report_path.read_text(encoding="utf-8"))
        assert "active_request" not in saved
        assert saved["failed_request"]["method"] == "GET"
        assert saved["failed_request"]["route"] == "/api/opportunities/page"
        assert saved["failed_request"]["error_type"] == "ReadTimeout"
        assert saved["last_measurement"]["container_current_mib"] == 115.9
        assert saved["last_measurement"]["container_peak_mib"] == 129.2


def test_soak_workflow_exposes_manual_smoke_without_schedules():
    workflow_path = Path(__file__).parents[2] / ".github" / "workflows" / "render-free-memory-soak.yml"
    workflow = yaml.load(workflow_path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)

    assert set(workflow["on"]) == {"workflow_dispatch"}
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["confirm_isolated_postgres"]["default"] == "no"
    assert inputs["test_mode"]["options"] == ["smoke", "full"]
    assert inputs["test_mode"]["default"] == "smoke"


def test_smoke_mode_skips_scale_expansion_and_sustained_soak(monkeypatch):
    class Response:
        status_code = 200
        headers = {"x-request-id": "synthetic-restart"}

        @staticmethod
        def json():
            return {"opportunity_catalog": {"total_unique": 1412}}

    seeded_sizes = []

    def seed(size):
        seeded_sizes.append(size)
        return {"total": size}

    def check_scale(size, _expected, report):
        report["scale"].append({"size": size, "endpoints": {"all_smoke_probes": "passed"}})

    monkeypatch.setattr(soak, "seed_database", seed)
    monkeypatch.setattr(soak, "start_backend", lambda _image, report=None: None)
    monkeypatch.setattr(soak, "check_scale", check_scale)
    monkeypatch.setattr(soak, "capture_container_diagnostics", lambda *_args: None)
    monkeypatch.setattr(soak, "record_last_measurement", lambda _report: None)
    monkeypatch.setattr(soak, "run", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(soak, "request", lambda *_args, **_kwargs: (Response(), 0.01))
    monkeypatch.setattr(soak, "memory_mib", lambda: 110.0)

    with TemporaryDirectory(prefix="ir-memory-smoke-") as directory:
        report_path = Path(directory) / "memory-soak-results.json"
        monkeypatch.setattr(sys, "argv", [
            "render_memory_soak.py", "--image", "synthetic-test-image", "--mode", "smoke",
            "--sizes", "1412,5000,10000", "--soak-minutes", "30", "--report", str(report_path),
        ])

        assert soak.main() == 0
        report = json.loads(report_path.read_text(encoding="utf-8"))

    assert seeded_sizes == [1412]
    assert report["status"] == "passed"
    assert report["smoke"] == {"status": "passed", "size": 1412}
    assert "soak" not in report


def test_container_diagnostics_keep_only_allowlisted_sanitized_sql_telemetry(monkeypatch):
    memory = {
        "rss_bytes": 104857600,
        "peak_rss_bytes": 125829120,
        "container_memory_bytes": 110100480,
        "container_memory_limit_bytes": 536870912,
        "container_memory_peak_bytes": 130023424,
    }
    line = (
        "http_request request_id=synthetic-request code_version=abc method=GET "
        "route=/api/stats?email=private@example.test status=200 duration_ms=5.0 "
        "active_at_start=1 active_after=0 sql_queries=4 "
        f"memory_before={memory} memory_after={memory} email=private@example.test"
    )

    def fake_run(command, **_kwargs):
        if command[:2] == ["docker", "inspect"]:
            return json.dumps([{
                "State": {"Status": "running", "ExitCode": 0, "OOMKilled": False},
                "RestartCount": 0,
                "HostConfig": {"Memory": 536870912},
            }])
        if command[:2] == ["docker", "logs"]:
            return line
        if command[:4] == ["docker", "exec", soak.BACKEND_NAME, "cat"]:
            return "Name: python\nVmRSS: 102400 kB\nVmHWM: 122880 kB\n"
        return ""

    monkeypatch.setattr(soak, "run", fake_run)
    monkeypatch.setattr(soak, "memory_mib", lambda: 105.0)
    monkeypatch.setattr(soak, "container_peak_mib", lambda: 124.0)
    report = {
        "phase": "scale:1412",
        "requests": [{"request_id": "synthetic-request", "route": "/api/stats"}],
    }

    soak.capture_container_diagnostics(report, "after_scale:1412")

    attempt = report["requests"][0]
    assert attempt["sql_queries"] == 4
    assert attempt["memory_before"]["rss_mib"] == 100.0
    assert attempt["memory_before"]["cgroup_limit_mib"] == 512.0
    assert report["last_measurement"]["process_rss_mib"] == 100.0
    assert report["last_measurement"]["oom_killed"] is False
    diagnostic = report["container_diagnostics"][0]
    assert diagnostic["state"]["restart_count"] == 0
    assert diagnostic["sanitized_container_logs"][0]["route"] == "/api/stats"
    assert "private@example.test" not in json.dumps(diagnostic)
