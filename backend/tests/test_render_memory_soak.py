from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
import pytest
import yaml
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.init_db import init_db
from app.db.session import Base, SessionLocal, get_db
from app.main import app
from app.models import AuthorizedAccount, Job, PublicOpportunity, ResumeProfile
from app.security import identity
from app.services.shared_opportunities import _profile_evaluation
from scripts import render_memory_soak as soak
from conftest import security_headers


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
    monkeypatch.setattr(settings, "authorized_user_emails", f"{soak.EMAIL_A},{soak.EMAIL_B},{soak.EMAIL_C}")
    monkeypatch.setattr(settings, "candidate_account_ids", json.dumps({soak.EMAIL_B: soak.OWNER_B, soak.EMAIL_C: soak.OWNER_C}))
    monkeypatch.setattr(
        identity,
        "INDEPENDENT_CANDIDATE_IDS",
        {soak.EMAIL_B: soak.OWNER_B, soak.EMAIL_C: soak.OWNER_C},
    )

    init_db()
    with SessionLocal() as db:
        for owner, email in soak.BENCHMARK_USERS:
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
    headers_c = soak.identity_headers(soak.EMAIL_C, soak.OWNER_C)
    for headers, expected_owner in ((headers_a, soak.OWNER_A), (headers_b, soak.OWNER_B), (headers_c, soak.OWNER_C)):
        claims = identity.validate_user_identity(headers["x-user-identity"])
        payload = _payload(headers["x-user-identity"])
        assert claims.primary_user_id == expected_owner
        assert payload["exp"] - payload["iat"] <= identity.MAX_TOKEN_LIFETIME_SECONDS
        assert headers["x-internal-api-secret"] == soak.TEST_INTERNAL_SECRET

    with TestClient(app) as client:
        for headers in (headers_a, headers_b, headers_c):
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
            AuthorizedAccount.email.in_((soak.EMAIL_A, soak.EMAIL_B, soak.EMAIL_C)),
            AuthorizedAccount.user_id.in_((soak.OWNER_A, soak.OWNER_B, soak.OWNER_C)),
        ))
        db.commit()


def test_controlled_profiles_score_the_same_synthetic_opportunity_differently():
    profile_a, resume_a = soak.synthetic_profile(
        soak.OWNER_A, skills=["Python", "C++", "Robotics", "Control Systems"]
    )
    profile_b, resume_b = soak.synthetic_profile(soak.OWNER_B, skills=["Music History"])
    opportunity = PublicOpportunity(
        id=77,
        source_key="synthetic-memory-test",
        external_key="same-opportunity",
        company="Synthetic Robotics Lab",
        title="Robotics Embedded Internship",
        description="A synthetic internship requiring Python, C++, robotics, and control systems.",
        location="Austin, United States",
        country="United States",
        category="job",
        official_url="https://example.test/same-opportunity",
        deadline=None,
        status="open",
        evidence_source="synthetic evidence",
        evidence_url="https://example.test/evidence",
        evidence_checked_at=None,
        payload_hash="a" * 64,
        imported_at=None,
    )

    evaluation_a = _profile_evaluation(opportunity, profile_a, resume_a)
    evaluation_b = _profile_evaluation(opportunity, profile_b, resume_b)

    assert opportunity.id == 77
    assert evaluation_a["score"] == 67
    assert evaluation_b["score"] == 59
    assert evaluation_a["matched_skills"]
    assert evaluation_b["matched_skills"] == []
    assert evaluation_a["score"] > evaluation_b["score"]


def test_recovered_health_request_clears_stale_failed_request():
    class Response:
        status_code = 200
        headers = {"x-request-id": "recovered-health"}

    class Client:
        def __init__(self):
            self.calls = 0

        def request(self, *_args, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise soak.httpx.ReadError("transient health read")
            return Response()

    report = {"phase": "start_backend:1412", "requests": []}
    client = Client()
    with pytest.raises(soak.httpx.ReadError):
        soak.request(client, "/health", {}, report=report)
    assert report["failed_request"]["route"] == "/health"

    response, _ = soak.request(client, "/health", {}, report=report)
    assert response.status_code == 200
    assert "failed_request" not in report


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


def test_synthetic_resume_studio_fixture_has_two_generatable_projects():
    from app.services.resume_studio import analyze_studio_profile

    _candidate, resume = soak.synthetic_profile(
        soak.OWNER_A, skills=["Python", "C++", "Robotics", "Control Systems"]
    )
    resume.projects_json = soak.synthetic_resume_studio_projects()
    analysis = analyze_studio_profile(resume, "general")
    assert analysis["can_generate"] is True
    assert sum(project["selected"] for project in analysis["projects"]) >= 2


def test_synthetic_best_resume_passes_strict_validation_and_pdf_pipeline(monkeypatch):
    from types import SimpleNamespace

    from app.services.best_resume import (
        best_resume_profile_snapshot,
        build_best_resume_job,
        build_best_resume_plan,
    )
    from app.services.resume_generation import generate_resume

    _candidate, resume = soak.synthetic_profile(
        soak.OWNER_A, skills=["Python", "C++", "Robotics", "Control Systems"]
    )
    resume.projects_json = soak.synthetic_resume_studio_projects()
    profile = SimpleNamespace(**best_resume_profile_snapshot(resume))
    plan = build_best_resume_plan(profile, soak.OWNER_A)
    monkeypatch.setattr(
        "app.services.resume_generation._compile_latex_artifact",
        lambda _source: (b"%PDF-1.4 synthetic", 1, 90.0),
    )

    content, _latex, pdf = generate_resume(
        build_best_resume_job(profile, soak.OWNER_A, plan), profile, 987654
    )

    assert pdf.startswith(b"%PDF")
    assert len(content.projects) == 2
    assert "documented" not in content.summary.lower()


def test_scale_reset_drops_only_the_guarded_postgres_schema_with_cascade(monkeypatch):
    from types import SimpleNamespace

    statements = []

    class FakeConnection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def exec_driver_sql(self, statement):
            statements.append(statement)

    class FakeEngine:
        dialect = SimpleNamespace(name="postgresql")

        def begin(self):
            return FakeConnection()

    monkeypatch.setattr(soak, "engine", FakeEngine())
    monkeypatch.setattr(soak, "safe_database_guard", lambda: None)

    soak.reset_database_schema()

    assert statements == ["DROP SCHEMA public CASCADE", "CREATE SCHEMA public"]


def test_soak_timeout_budgets_distinguish_normal_scoring_and_document_requests():
    assert soak.timeout_for("GET", "/api/applications").read == 15
    assert soak.timeout_for("GET", "/api/stats").read == 45
    assert soak.timeout_for("GET", "/api/opportunities/page?country=Mexico").read == 45
    assert soak.timeout_for("POST", "/api/resume-studio/resumes").read == 90
    assert soak.timeout_for("GET", "/api/generated-resumes/42/pdf").read == 15
    assert soak.selected_sizes("smoke", "1412,5000,10000") == [1412]
    assert soak.selected_sizes("full", "1412,5000,10000") == [1412, 5000, 10000]


def test_container_database_url_uses_only_the_local_disposable_database(monkeypatch):
    monkeypatch.setattr(
        soak,
        "settings",
        type("Settings", (), {"database_url": "postgresql+psycopg://postgres:postgres@127.0.0.1:55439/internship_test"})(),
    )
    assert soak.container_database_url() == (
        "postgresql+psycopg://postgres:postgres@host.docker.internal:55439/internship_test"
    )

    monkeypatch.setattr(
        soak,
        "settings",
        type("Settings", (), {"database_url": "postgresql+psycopg://user:password@db.example.test/app"})(),
    )
    with pytest.raises(RuntimeError, match="local disposable PostgreSQL"):
        soak.container_database_url()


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


def test_http_error_report_keeps_sanitized_detail_but_drops_submitted_values():
    class Response:
        status_code = 422
        headers = {"x-request-id": "synthetic-422"}

        @staticmethod
        def json():
            return {"detail": [{
                "loc": ["body", "email"], "msg": f"invalid value {soak.EMAIL_B}",
                "type": "value_error", "input": "private-input-must-not-be-kept",
            }]}

    class Client:
        def request(self, *_args, **_kwargs):
            return Response()

    with TemporaryDirectory(prefix="ir-memory-http-error-") as directory:
        report = {"report_path": str(Path(directory) / "report.json"), "phase": "resume_studio", "requests": []}
        response, _ = soak.request(Client(), "/api/resume-studio/analysis", {}, method="GET", report=report)
        assert response.status_code == 422
        saved = json.loads(Path(report["report_path"]).read_text(encoding="utf-8"))
        detail = saved["failed_request"]["error_detail"]
        assert detail == [{"location": "body.email", "message": "invalid value [redacted]", "type": "value_error"}]
        serialized = json.dumps(saved)
        assert "private-input-must-not-be-kept" not in serialized
        assert soak.EMAIL_B not in serialized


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
    workflow_source = workflow_path.read_text(encoding="utf-8")
    workflow = yaml.load(workflow_source, Loader=yaml.BaseLoader)

    assert set(workflow["on"]) == {"pull_request", "workflow_dispatch"}
    assert "  schedule:" not in workflow_source
    assert workflow["jobs"]["isolated-postgres-and-512m-container"]["if"] == "${{ github.event_name == 'pull_request' || inputs.confirm_isolated_postgres == 'yes' }}"
    assert "github.event_name == 'pull_request' && 'smoke' || inputs.test_mode" in workflow_source
    assert "github.event_name == 'pull_request' && '30' || inputs.soak_minutes" in workflow_source
    inputs = workflow["on"]["workflow_dispatch"]["inputs"]
    assert inputs["confirm_isolated_postgres"]["default"] == "no"
    assert inputs["test_mode"]["options"] == ["smoke", "full"]
    assert inputs["test_mode"]["default"] == "smoke"


def test_smoke_mode_skips_scale_expansion_and_sustained_soak(monkeypatch):
    class Response:
        status_code = 200
        headers = {"x-request-id": "synthetic-restart"}

        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    seeded_sizes = []

    def seed(size):
        seeded_sizes.append(size)
        return {
            "total": size,
            "private_job_ids": {soak.OWNER_A: 10, soak.OWNER_B: 11, soak.OWNER_C: 12},
        }

    def check_scale(size, _expected, report):
        report["scale"].append({
            "size": size,
            "endpoints": {"all_smoke_probes": "passed"},
            "profile_scores": {"same_opportunity_id": -1, "owner_a": 67, "owner_b": 59},
            "score_persistence_snapshot": {"opportunity_id": -1, "owner_a": 67, "owner_b": 59},
        })

    def request_stub(_client, path, headers, **_kwargs):
        if path == "/health":
            return Response({"status": "ok"}), 0.01
        if path == "/api/stats":
            return Response({"opportunity_catalog": {"total_unique": 1413}}), 0.01
        owner = _payload(headers["x-user-identity"])["sub"]
        score = 67 if owner == soak.OWNER_A else 59
        if "Synthetic%20Private%20Robotics%20Internship" in path:
            return Response({"items": [{"id": {soak.OWNER_A: 10, soak.OWNER_B: 11, soak.OWNER_C: 12}[owner], "fit_score": score}]}), 0.01
        return Response({"items": [{"id": -1, "fit_score": score}]}), 0.01

    monkeypatch.setattr(soak, "seed_database", seed)
    monkeypatch.setattr(soak, "start_backend", lambda _image, report=None: None)
    monkeypatch.setattr(soak, "check_scale", check_scale)
    monkeypatch.setattr(soak, "capture_container_diagnostics", lambda *_args: None)
    monkeypatch.setattr(soak, "record_last_measurement", lambda _report: None)
    monkeypatch.setattr(soak, "run", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(soak, "request", request_stub)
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


def test_shared_catalog_database_ids_use_public_api_identity_namespace():
    assert soak.public_opportunity_api_id(1) == -1
    assert soak.public_opportunity_api_id(14_122) == -14_122


def test_seed_database_returns_private_job_ids_after_session_closes(monkeypatch):
    test_engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    monkeypatch.setattr(soak, "engine", test_engine)
    monkeypatch.setattr(soak, "reset_database_schema", lambda: Base.metadata.drop_all(test_engine))
    try:
        seeded = soak.seed_database(3)
        private_job_ids = seeded["private_job_ids"]
        assert set(private_job_ids) == {owner for owner, _email in soak.BENCHMARK_USERS}
        with Session(test_engine) as db:
            assert all(db.get(Job, job_id) is not None for job_id in private_job_ids.values())
    finally:
        test_engine.dispose()


def test_full_benchmark_flow_handles_all_simulated_http_responses(monkeypatch, capsys):
    class Response:
        status_code = 200

        def __init__(self, payload=None, content=b"{}", request_id="synthetic-response"):
            self.payload = payload or {}
            self.content = content
            self.headers = {"x-request-id": request_id}

        def json(self):
            return self.payload

    class SimulatedClient:
        def __init__(self):
            self.routes = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def request(self, method, url, *, headers, timeout, json):
            route = urlsplit(url).path
            query = parse_qs(urlsplit(url).query)
            owner = _payload(headers["x-user-identity"])["sub"] if headers and "x-user-identity" in headers else ""
            self.routes.append((method, route))
            if route == "/health":
                return Response({"status": "ok"})
            if route == "/api/stats":
                return Response({"opportunity_catalog": {
                    "total_unique": 1413,
                    "private_unique": 2,
                    "shared_unique": 1411,
                    "by_country": {"Mexico": 43},
                    "guadalajara_zmg": 21,
                    "public_verified_open": 9,
                }})
            if route == "/api/opportunities/page":
                if query.get("favorite") == ["true"]:
                    total = 2 if owner == soak.OWNER_A else 1
                elif query.get("program_type") == ["Research Internship"]:
                    total = 156
                elif query.get("country") == ["Mexico"] and query.get("q") == ["Guadalajara"]:
                    total = 21
                elif query.get("country") == ["Mexico"]:
                    total = 43
                elif query.get("country") == ["United States"]:
                    total = 356
                elif query.get("country") == ["Canada"]:
                    total = 291
                else:
                    total = 1
                score = 67 if owner == soak.OWNER_A else 59
                item_id = {soak.OWNER_A: 10, soak.OWNER_B: 11, soak.OWNER_C: 12}[owner] if "Synthetic%20Private%20Robotics%20Internship" in url else -1
                return Response({"total": total, "items": [{
                    "id": item_id, "fit_score": score, "notes": "", "status": "Unknown",
                    "official_url": "https://example.test/opportunities/1412/0",
                }] if total else []})
            if route == "/api/applications":
                return Response([{"id": 1}, {"id": 2}] if owner == soak.OWNER_A else [])
            if route == "/api/resume-studio/resumes" and method == "POST":
                return Response({"pdf_url": "/api/generated-resumes/10/pdf"})
            if route == "/api/best-resume/versions" and method == "POST":
                return Response({"status": "queued"})
            if route == "/api/best-resume/versions":
                return Response([{"status": "compiled", "pdf_url": "/api/generated-resumes/20/pdf"}])
            if route.endswith("/pdf"):
                return Response({}, b"%PDF-synthetic")
            return Response({})

    class FakeTime:
        def __init__(self, perf_counter):
            self.now = 0.0
            self._perf_counter = perf_counter

        def monotonic(self):
            return self.now

        def time(self):
            return 1_798_000_000.0 + self.now

        def sleep(self, seconds):
            self.now += seconds

        def perf_counter(self):
            return self._perf_counter()

    simulated_client = SimulatedClient()
    fake_time = FakeTime(soak.time.perf_counter)
    expected = {
        "Mexico": 43, "United States": 356, "Canada": 291,
        "Guadalajara ZMG": 21, "verified_open": 9, "research": 156,
        "private_job_ids": {soak.OWNER_A: 10},
    }
    monkeypatch.setattr(soak.httpx, "Client", lambda: simulated_client)
    monkeypatch.setattr(soak, "time", fake_time)
    monkeypatch.setattr(soak, "seed_database", lambda _size: expected | {"private_job_ids": {soak.OWNER_A: 10, soak.OWNER_B: 11, soak.OWNER_C: 12}})
    monkeypatch.setattr(soak, "start_backend", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(soak, "capture_container_diagnostics", lambda *_args: None)
    monkeypatch.setattr(soak, "record_last_measurement", lambda *_args: None)
    monkeypatch.setattr(soak, "memory_mib", lambda: 120.0)
    monkeypatch.setattr(soak, "container_peak_mib", lambda: 130.0)
    monkeypatch.setattr(soak, "owner_progress_snapshot", lambda _engine, owners: {
        owner: {"evaluations": 1413, "private": 1} for owner in owners
    })
    monkeypatch.setattr(soak, "update_private_benchmark_job", lambda *_args: None)
    worker_commands = []

    def fake_run(command, **_kwargs):
        if command[:2] == ["docker", "inspect"]:
            return json.dumps([{
                "State": {"Status": "running", "ExitCode": 0, "OOMKilled": False},
                "RestartCount": 0,
            }])
        if command[:4] == ["docker", "exec", "--workdir", "/app"]:
            worker_commands.append(command)
            if "--no-enqueue" in command:
                return json.dumps({"claimed": 0, "completed": 0, "retried": 0, "failed": 0})
            if command[-1] == "20000":
                return json.dumps({"claimed": 4239, "completed": 4239, "retried": 0, "failed": 0})
            if command[-1] == "500":
                return json.dumps({"claimed": 1, "completed": 1, "retried": 0, "failed": 0})
            return json.dumps({"claimed": 1, "completed": 1, "retried": 0, "failed": 0})
        return ""
    monkeypatch.setattr(soak, "run", fake_run)

    with TemporaryDirectory(prefix="ir-memory-full-flow-") as directory:
        report_path = Path(directory) / "memory-soak-results.json"
        monkeypatch.setattr(sys, "argv", [
            "render_memory_soak.py", "--image", "synthetic-image", "--mode", "full",
            "--sizes", "1412", "--soak-minutes", "1", "--report", str(report_path),
        ])

        assert soak.main() == 0
        report = json.loads(report_path.read_text(encoding="utf-8"))

    assert report["status"] == "passed"
    assert len(worker_commands) == 4
    assert worker_commands[0][5:8] == ["python", "-m", "scripts.process_public_opportunity_evaluations"]
    assert report["scale"][0]["persistent_evaluation_batch"]["completed"] == 4239
    assert report["scale"][0]["unchanged_evaluation_batch"]["completed"] == 0
    profile_scores = report["scale"][0]["profile_scores"]
    assert profile_scores["same_opportunity_id"] == -1
    assert profile_scores["owner_a"] == 67 and profile_scores["owner_b"] == 59
    assert report["scale"][0]["score_persistence_snapshot"]["opportunity_id"] == -1
    assert report["soak"]["cycles"] == 2
    assert report["restart"]["status"] == "passed"
    assert report["restart"]["persistent_scores"] == "passed"
    assert ("GET", "/api/opportunities/page") in simulated_client.routes
    assert ("GET", "/api/generated-resumes/10/pdf") in simulated_client.routes
    assert ("GET", "/api/generated-resumes/20/pdf") in simulated_client.routes
    assert ("GET", "/api/jobs") in simulated_client.routes
    assert not any("kospie" in route.casefold() for _method, route in simulated_client.routes)
    capsys.readouterr()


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
    scoring_line = (
        "scoring_stages operation=owner_projection candidates=3 scored_or_cached=3 scoring_ms=2.0 total_ms=4.0 "
        "normalization_calls=3 normalization_ms=0.7 eligibility_calls=3 eligibility_ms=0.8"
    )
    memory_line = "memory_operation request_id=synthetic-request operation=dashboard_catalog_summary duration_ms=5.0 records=1412"

    def fake_run(command, **_kwargs):
        if command[:2] == ["docker", "inspect"]:
            return json.dumps([{
                "State": {"Status": "running", "ExitCode": 0, "OOMKilled": False},
                "RestartCount": 0,
                "HostConfig": {"Memory": 536870912},
            }])
        if command[:2] == ["docker", "logs"]:
            return f"{line}\n{scoring_line}\n{memory_line}"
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
    assert diagnostic["sanitized_container_logs"][1]["operation"] == "owner_projection"
    assert diagnostic["sanitized_container_logs"][1]["normalization_calls"] == "3"
    assert diagnostic["sanitized_container_logs"][2]["event"] == "memory_operation"
    assert report["http_telemetry"][0]["sql_queries"] == "4"
    assert "private@example.test" not in json.dumps(diagnostic)


def test_scoring_stage_metrics_aggregate_counts_and_duration_without_content(caplog):
    from app.services.memory_metrics import record_scoring_stage, scoring_stage_scope

    with caplog.at_level("INFO", logger="internship_radar.memory"):
        with scoring_stage_scope("synthetic_projection"):
            record_scoring_stage("skills", 2.5)
            record_scoring_stage("skills", 1.5)

    assert "operation=synthetic_projection" in caplog.text
    assert "skills_calls=2 skills_ms=4.0" in caplog.text
    assert "Synthetic Candidate" not in caplog.text


def test_backend_startup_enables_application_telemetry_on_stdout(monkeypatch):
    commands = []
    monkeypatch.setattr(
        soak,
        "settings",
        type("Settings", (), {"database_url": "postgresql+psycopg://postgres:postgres@127.0.0.1:5432/postgres"})(),
    )
    monkeypatch.setattr(soak, "run", lambda command, **_kwargs: commands.append(command) or "")
    monkeypatch.setattr(soak, "time", soak.time)
    # The fake Docker command also needs health to return immediately.
    class Response:
        status_code = 200
        headers = {}

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def request(self, *_args, **_kwargs):
            return Response()

    monkeypatch.setattr(soak.httpx, "Client", Client)
    soak.start_backend("synthetic-image")
    python_code = commands[1][commands[1].index("python") + 2]
    assert "logging.basicConfig(level=logging.INFO,stream=sys.stdout" in python_code
    assert "log_config=None" in python_code
