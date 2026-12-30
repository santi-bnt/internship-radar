"""Disposable PostgreSQL + 512 MiB Docker load/soak test. Never use with production URLs."""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from sqlalchemy.engine import make_url
from app.core.config import settings
from app.db.session import Base, engine
from app.models import Application, AuthorizedAccount, Job, OpportunityTracking, PublicOpportunity, PublicOpportunityTracking, ResumeProfile, UserProfile

BACKEND_NAME = "internship-radar-memory-soak"
BASE_URL = "http://127.0.0.1:18080"
OWNER_A = "memory-soak-owner-a"
OWNER_B = "memory-soak-owner-b"
OWNER_C = "memory-soak-owner-c"
EMAIL_A = "memory-a@example.test"
EMAIL_B = "memory-b@example.test"
EMAIL_C = "memory-c@example.test"
BENCHMARK_USERS = ((OWNER_A, EMAIL_A), (OWNER_B, EMAIL_B), (OWNER_C, EMAIL_C))
TEST_SECRET = "isolated-memory-soak-signing-secret"
TEST_INTERNAL_SECRET = "isolated-memory-soak-internal-secret"
TEST_TOKEN_TTL_SECONDS = 90
NORMAL_TIMEOUT = httpx.Timeout(connect=3.0, read=15.0, write=15.0, pool=3.0)
SCORING_TIMEOUT = httpx.Timeout(connect=3.0, read=45.0, write=15.0, pool=3.0)
DOCUMENT_TIMEOUT = httpx.Timeout(connect=3.0, read=90.0, write=30.0, pool=3.0)
_REPORT_WRITE_LOCK = threading.Lock()


def run(command: list[str], *, check: bool = True, capture: bool = True) -> str:
    result = subprocess.run(command, check=False, capture_output=capture, text=True)
    if check and result.returncode:
        raise RuntimeError(f"Command failed ({result.returncode}): {command[0]} {command[1:3]}\n{result.stderr[-3000:]}")
    return result.stdout.strip()


def safe_database_guard() -> None:
    if engine.dialect.name != "postgresql":
        raise RuntimeError("Refusing to run: the stress fixture requires PostgreSQL.")
    host = urlsplit(settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)).hostname
    if host not in {"localhost", "127.0.0.1"}:
        raise RuntimeError("Refusing destructive fixture setup: DATABASE_URL must point to local disposable PostgreSQL.")


def container_database_url() -> str:
    """Connect the isolated container to the same explicitly local test database."""
    url = make_url(settings.database_url)
    if url.host not in {"localhost", "127.0.0.1"}:
        raise RuntimeError("Refusing container setup: DATABASE_URL must point to local disposable PostgreSQL.")
    return url.set(host="host.docker.internal").render_as_string(hide_password=False)


def reset_database_schema() -> None:
    """Reset only the guarded disposable PostgreSQL schema between scales."""
    safe_database_guard()
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP SCHEMA public CASCADE")
        connection.exec_driver_sql("CREATE SCHEMA public")


def synthetic_profile(owner: str, *, skills: list[str]) -> tuple[UserProfile, ResumeProfile]:
    evidence_label = "Relevant Skills" if skills else "No Recorded Skills"
    profile = UserProfile(
        owner_user_id=owner,
        full_name="Synthetic Memory Candidate",
        degree="B.S. Robotics and Digital Systems Engineering",
        university="Synthetic Test University",
        graduation_year=2028,
        gpa=3.7,
        nationality="Mexico",
        citizenship_country="Mexico",
        skills=skills,
        projects=[{"name": f"Synthetic {evidence_label} Project", "details": "Public test-only evidence."}],
        preferred_roles=["Robotics Intern"],
    )
    resume = ResumeProfile(
        user_id=owner,
        full_name="Synthetic Memory Candidate",
        email="synthetic@example.test",
        location="Guadalajara, Jalisco, Mexico",
        headline="Robotics and Digital Systems Engineering Student",
        education_json=[{
            "institution": "Synthetic Test University",
            "degree": "B.S. Robotics and Digital Systems Engineering",
            "location": "Guadalajara, Jalisco, Mexico",
            "graduation": "Expected Graduation: June 2028",
            "gpa": "3.7/4.0",
            "coursework": ["Embedded Systems", "Control Systems"],
        }],
        skills_json=skills,
        experience_json=[],
        coursework_json=["Embedded Systems", "Control Systems"],
        certifications_json=[],
        languages_json=[],
        language_credentials_json=[],
        github_evidence_json=[],
        forbidden_claims_json=[],
        projects_json=[{
            "name": f"Synthetic {evidence_label} Project",
            "technologies": list(skills),
            "bullets": ["Recorded synthetic benchmark evidence.", "Validated a repeatable test result."],
        }],
    )
    return profile, resume


def synthetic_resume_studio_projects() -> list[dict]:
    return [
        {
            "name": "Synthetic Embedded Control System",
            "technologies": ["Python", "C++", "Robotics", "Control Systems"],
            "bullets": [
                "Implemented a synthetic controller that integrated simulated sensors and actuators through bounded interfaces and repeatable state transitions.",
                "Validated control behavior with deterministic tests, recorded measurements, and automated checks across multiple simulated operating conditions.",
            ],
        },
        {
            "name": "Synthetic Telemetry Gateway",
            "technologies": ["Python", "C++", "Robotics"],
            "bullets": [
                "Built a synthetic message router connecting controller records, sensor samples, and application services through documented interfaces.",
                "Tested serial framing, malformed input recovery, and stable message delivery with isolated benchmark data and repeatable test runs.",
            ],
        },
    ]


def seed_database(size: int) -> dict[str, int]:
    reset_database_schema()
    Base.metadata.create_all(engine)
    mexico = round(size * 44 / 1412)
    united_states = round(size * 356 / 1412)
    canada = round(size * 291 / 1412)
    zmg = round(size * 22 / 1412)
    expected = {"Mexico": mexico, "United States": united_states, "Canada": canada}
    now = datetime.now(timezone.utc)
    rows: list[PublicOpportunity] = []
    for index in range(size):
        if index < mexico:
            country = "Mexico"
            location = "Guadalajara, Jalisco, Mexico" if index < zmg else "Monterrey, Mexico"
        elif index < mexico + united_states:
            country, location = "United States", "Austin, United States"
        elif index < mexico + united_states + canada:
            country, location = "Canada", "Toronto, Canada"
        else:
            country, location = "Germany", "Munich, Germany"
        category = "research" if index % 9 == 0 else "job"
        verified = index < 10
        rows.append(PublicOpportunity(
            source_key="synthetic-memory-soak",
            external_key=f"synthetic-{size}-{index}",
            company=f"Synthetic Company {index % 100}",
            title="Robotics Embedded Internship" if index == 0 else f"Synthetic Opportunity {index}",
            description=("Synthetic role. Required skills: Python, C++, robotics, control systems. " * 16)[:1800],
            location=location,
            country=country,
            category=category,
            official_url=f"https://example.test/opportunities/{size}/{index}",
            status="open" if verified else "unknown",
            evidence_source="synthetic official source" if verified else "",
            evidence_url=f"https://example.test/evidence/{size}/{index}" if verified else "",
            evidence_checked_at=now if verified else None,
            payload_hash=f"{index:064x}",
        ))
    profile_a, resume_a = synthetic_profile(OWNER_A, skills=["Python", "C++", "Robotics", "Control Systems"])
    resume_studio_projects = synthetic_resume_studio_projects()
    resume_a.projects_json = resume_studio_projects
    profile_a.projects = [
        {"name": item["name"], "details": "Isolated synthetic project evidence."}
        for item in resume_studio_projects
    ]
    profile_b, resume_b = synthetic_profile(OWNER_B, skills=["Music History"])
    profile_c, resume_c = synthetic_profile(OWNER_C, skills=["Data Science", "Statistics"])
    private_jobs = [Job(
        owner_user_id=owner, source_name="synthetic-memory-soak",
        source_url=f"https://example.test/private/{size}/{owner}",
        company=f"Synthetic Private {owner}", title="Synthetic Private Robotics Internship",
        country="Germany", location="Munich, Germany",
        status="saved", description="Synthetic private role. Required skills: Python, robotics, control systems.",
        apply_url=f"https://example.test/private/{size}/{owner}", raw_data_hash=f"private-{size}-{owner}",
    ) for owner, _email in BENCHMARK_USERS]
    duplicate_jobs = [Job(
        owner_user_id=owner, source_name="synthetic-memory-soak", source_url=rows[0].official_url,
        company="Synthetic Company 0", title="Robotics Embedded Internship", status="saved",
        description="Synthetic private materialization of the public opportunity.", apply_url=rows[0].official_url,
        raw_data_hash=f"duplicate-{size}-{owner}",
    ) for owner, _email in BENCHMARK_USERS]
    from sqlalchemy.orm import Session

    with Session(engine) as db:
        db.add_all([
            AuthorizedAccount(user_id=OWNER_A, email=EMAIL_A, provider="google", is_active=True),
            AuthorizedAccount(user_id=OWNER_B, email=EMAIL_B, provider="google", is_active=True),
            AuthorizedAccount(user_id=OWNER_C, email=EMAIL_C, provider="google", is_active=True),
            profile_a,
            profile_b,
            profile_c,
            resume_a,
            resume_b,
            resume_c,
            *private_jobs,
            *duplicate_jobs,
        ])
        db.add_all(rows)
        db.flush()
        # Copy primitive identifiers before commit expires mapped objects and
        # before the Session closes; the report uses them after this block.
        private_job_ids = {
            owner: job.id for (owner, _email), job in zip(BENCHMARK_USERS, private_jobs)
        }
        db.add_all([
            PublicOpportunityTracking(owner_user_id=OWNER_A, public_opportunity_id=rows[0].id, details={"favorite": True, "notes": "synthetic private note"}),
            PublicOpportunityTracking(owner_user_id=OWNER_B, public_opportunity_id=rows[0].id, details={"favorite": False}),
            *(OpportunityTracking(owner_user_id=owner, job_id=job.id, details={"favorite": True, "notes": "synthetic private note"})
              for (owner, _email), job in zip(BENCHMARK_USERS, private_jobs)),
            Application(owner_user_id=OWNER_A, job_id=private_jobs[0].id, company=private_jobs[0].company,
                        status="Applied", notes="synthetic applied private opportunity"),
        ])
        db.commit()
    return {**expected, "Mexico": max(0, mexico - 1), "Guadalajara ZMG": max(0, zmg - 1),
            "total": size, "verified_open": 9,
            "research": max(0, len(range(0, size, 9)) - 1),
            "private_job_ids": private_job_ids}


def identity_headers(email: str, owner: str) -> dict[str, str]:
    now = int(time.time())
    payload = {"v": 1, "sub": owner, "email": email, "iat": now, "exp": now + TEST_TOKEN_TTL_SECONDS,
               "aud": "internship-radar-api", "purpose": "user_request", "nonce": f"soak-{now}-{owner}"}
    encoded = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).rstrip(b"=").decode()
    signature = base64.urlsafe_b64encode(hmac.new(TEST_SECRET.encode(), encoded.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    return {"x-internal-api-secret": TEST_INTERNAL_SECRET, "x-user-identity": f"{encoded}.{signature}"}


def start_backend(image: str, report: dict | None = None) -> None:
    run(["docker", "rm", "-f", BACKEND_NAME], check=False)
    run([
        "docker", "run", "-d", "--name", BACKEND_NAME,
        "--memory=512m", "--memory-swap=512m",
        "--add-host=host.docker.internal:host-gateway",
        "-p", "127.0.0.1:18080:8000",
        "-e", f"DATABASE_URL={container_database_url()}",
        "-e", "ENVIRONMENT=production", "-e", "APP_ACCESS_ENABLED=true",
        "-e", f"INTERNAL_API_SECRET={TEST_INTERNAL_SECRET}",
        "-e", f"USER_IDENTITY_SIGNING_SECRET={TEST_SECRET}",
        "-e", f"PRIMARY_USER_ID={OWNER_A}",
        "-e", f"AUTHORIZED_USER_EMAILS={EMAIL_A},{EMAIL_B},{EMAIL_C}",
        "-e", f'CANDIDATE_ACCOUNT_IDS={{"{EMAIL_B}":"{OWNER_B}","{EMAIL_C}":"{OWNER_C}"}}',
        "-e", "SCHEDULER_ENABLED=false", "-e", "SEARCH_SCHEDULER_ENABLED=false",
        "-e", "LOCAL_DEVELOPMENT_MODE=false", "-e", "RESUME_GENERATION_GLOBAL_CONCURRENCY=1",
        "-e", "PDF_MEMORY_DIAGNOSTICS=1",
        image,
        "python", "-c",
        (
            "import logging,sys,uvicorn; "
            "logging.basicConfig(level=logging.INFO,stream=sys.stdout,format='%(message)s',force=True); "
            "uvicorn.run('app.main:app',host='0.0.0.0',port=8000,lifespan='off',"
            "limit_concurrency=4,timeout_keep_alive=5,log_config=None,access_log=False)"
        ),
    ])
    deadline = time.monotonic() + 120
    health_timeout = httpx.Timeout(connect=1.0, read=2.0, write=2.0, pool=1.0)
    with httpx.Client() as client:
        while time.monotonic() < deadline:
            try:
                response, _ = request(client, "/health", {}, report=report, timeout_override=health_timeout)
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(1)
    logs = run(["docker", "logs", BACKEND_NAME], check=False)
    raise RuntimeError(f"Isolated backend did not become ready. Last container logs:\n{logs[-5000:]}")


def memory_mib() -> float:
    value = run(["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", BACKEND_NAME])
    match = re.search(r"([0-9.]+)\s*(KiB|MiB|GiB|KB|MB|GB)", value, re.I)
    if not match:
        raise RuntimeError(f"Could not parse Docker memory usage: {value}")
    amount, unit = float(match.group(1)), match.group(2).casefold()
    return amount / 1024 if unit in {"kib", "kb"} else amount * 1024 if unit in {"gib", "gb"} else amount


def container_peak_mib() -> float | None:
    for path in ("/sys/fs/cgroup/memory.peak", "/sys/fs/cgroup/memory/memory.max_usage_in_bytes"):
        result = subprocess.run(["docker", "exec", BACKEND_NAME, "cat", path], capture_output=True, text=True, check=False)
        if result.returncode == 0:
            try:
                return int(result.stdout.strip()) / 1048576
            except ValueError:
                return None
    return None


def record_last_measurement(report: dict) -> None:
    current = None
    peak = None
    try:
        current = round(memory_mib(), 1)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    try:
        value = container_peak_mib()
        peak = round(value, 1) if value is not None else None
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    rss = hwm = None
    cgroup_stat: dict[str, float] = {}
    try:
        status = run(["docker", "exec", BACKEND_NAME, "cat", "/proc/1/status", "/sys/fs/cgroup/memory.stat"], check=False)
        rss_match = re.search(r"(?m)^VmRSS:\s+(\d+)\s+kB", status)
        hwm_match = re.search(r"(?m)^VmHWM:\s+(\d+)\s+kB", status)
        rss = round(int(rss_match.group(1)) / 1024, 1) if rss_match else None
        hwm = round(int(hwm_match.group(1)) / 1024, 1) if hwm_match else None
        for key in ("anon", "file", "file_mapped", "inactive_file", "kernel", "kernel_stack", "pagetables", "slab", "sock"):
            match = re.search(rf"(?m)^{key}\s+(\d+)$", status)
            if match:
                cgroup_stat[f"{key}_mib"] = round(int(match.group(1)) / 1048576, 1)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    state = None
    try:
        inspection = json.loads(run(["docker", "inspect", BACKEND_NAME], check=False) or "[]")
        if inspection:
            state = inspection[0].get("State", {})
            restart_count = inspection[0].get("RestartCount", 0)
        else:
            restart_count = None
    except (TypeError, ValueError, json.JSONDecodeError):
        restart_count = None
    report["last_measurement"] = {
        "phase": report.get("phase", "unknown"),
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "container_current_mib": current,
        "container_peak_mib": peak,
        "process_rss_mib": rss,
        "process_hwm_mib": hwm,
        "cgroup_memory_stat_mib": cgroup_stat,
        "oom_killed": state.get("OOMKilled") if state else None,
        "restart_count": restart_count,
    }


def capture_container_diagnostics(report: dict, phase: str) -> None:
    inspection_text = run(["docker", "inspect", BACKEND_NAME], check=False)
    state_summary = None
    if inspection_text:
        try:
            inspection = json.loads(inspection_text)[0]
            state = inspection.get("State", {})
            state_summary = {
                "status": state.get("Status"),
                "exit_code": state.get("ExitCode"),
                "oom_killed": state.get("OOMKilled", False),
                "restart_count": inspection.get("RestartCount", 0),
                "memory_limit_bytes": inspection.get("HostConfig", {}).get("Memory"),
            }
        except (IndexError, TypeError, ValueError, json.JSONDecodeError):
            state_summary = {"inspect_available": False}
    logs = run(["docker", "logs", BACKEND_NAME], check=False)
    allowed = {"request_id", "code_version", "method", "route", "status", "duration_ms",
               "active_at_start", "active_after", "sql_queries", "memory_before", "memory_after"}
    telemetry: list[dict[str, str]] = []
    sanitized_logs: list[dict[str, str]] = []
    pdf_memory: list[dict] = []
    for line in logs.splitlines():
        if line.startswith('{"event":"pdf_compile_memory"'):
            try:
                sample = json.loads(line)
            except (TypeError, ValueError, json.JSONDecodeError):
                sample = None
            if isinstance(sample, dict) and sample.get("event") == "pdf_compile_memory":
                pdf_memory.append(sample)
                sanitized_logs.append(sample)
            continue
        if "http_request " not in line and "scoring_stages " not in line and "memory_operation " not in line:
            continue
        fields = dict(re.findall(r"([a-z_]+)=([^\s]+)", line))
        event_type = (
            "http_request" if "http_request " in line
            else "scoring_stages" if "scoring_stages " in line
            else "memory_operation"
        )
        if event_type in {"scoring_stages", "memory_operation"}:
            stage_allowed = {
                "request_id", "operation", "records", "cached_scores", "recommendations", "candidates",
                "scored_or_cached", "persisted_evaluations", "queued", "scoring_ms", "request_scoring_ms",
                "total_ms", "duration_ms", "failed", "error_type",
            }
            for stage in (
                "normalization", "eligibility", "skills", "freshness", "decision_and_result",
                "evaluation", "job_materialization", "response_materialization", "deduplication",
                "score_cache_hit", "score_cache_miss", "score_cache_wait", "evaluation_queue",
            ):
                stage_allowed.update({f"{stage}_calls", f"{stage}_ms"})
            clean_stage = {"event": event_type, **{key: value for key, value in fields.items() if key in stage_allowed}}
            if clean_stage.get("operation"):
                sanitized_logs.append(clean_stage)
            continue
        for label in ("memory_before", "memory_after"):
            snapshot = re.search(rf"{label}=(\{{.*?\}})(?=\s+[a-z_]+=|$)", line)
            if snapshot:
                fields[label] = snapshot.group(1)
        clean = {key: value for key, value in fields.items() if key in allowed}
        if "route" in clean:
            clean["route"] = route_name(clean["route"])
        if clean:
            telemetry.append(clean)
            sanitized_logs.append({"event": event_type, **clean})
    by_id = {item.get("request_id"): item for item in telemetry if item.get("request_id")}
    for attempt in report.get("requests", []):
        match = by_id.get(attempt.get("request_id"))
        if match and match.get("sql_queries", "").isdigit():
            attempt["sql_queries"] = int(match["sql_queries"])
            attempt["backend_duration_ms"] = float(match["duration_ms"])
            for label in ("memory_before", "memory_after"):
                snapshot = match.get(label, "")
                metrics = {}
                for key, output_key in (("rss_bytes", "rss_mib"), ("peak_rss_bytes", "peak_rss_mib"),
                                        ("container_memory_bytes", "cgroup_current_mib"),
                                        ("container_memory_limit_bytes", "cgroup_limit_mib"),
                                        ("container_memory_peak_bytes", "cgroup_peak_mib")):
                    found = re.search(rf"['\"]{key}['\"]:\s*(\d+)", snapshot)
                    metrics[output_key] = round(int(found.group(1)) / 1048576, 1) if found else None
                attempt[label] = metrics
    report.setdefault("container_diagnostics", []).append({
        "phase": phase,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "state": state_summary,
        "http_telemetry": telemetry[-200:],
        "sanitized_container_logs": sanitized_logs[-500:],
    })
    http_by_id = {
        item.get("request_id"): item
        for item in report.get("http_telemetry", [])
        if item.get("request_id")
    }
    http_by_id.update({item.get("request_id"): item for item in telemetry if item.get("request_id")})
    report["http_telemetry"] = list(http_by_id.values())[-500:]
    sanitized_by_key = {
        (item.get("event"), item.get("request_id"), json.dumps(item, sort_keys=True)): item
        for item in report.get("sanitized_container_logs", [])
    }
    sanitized_by_key.update({
        (item.get("event"), item.get("request_id"), json.dumps(item, sort_keys=True)): item
        for item in sanitized_logs
    })
    report["sanitized_container_logs"] = list(sanitized_by_key.values())[-1000:]
    report["pdf_memory_diagnostics"] = pdf_memory
    record_last_measurement(report)
    persist_report(report)


def safe_error(exc: Exception) -> dict[str, str]:
    message = str(exc)[:2000]
    for value in (TEST_SECRET, TEST_INTERNAL_SECRET, EMAIL_A, EMAIL_B, EMAIL_C, OWNER_A, OWNER_B, OWNER_C):
        message = message.replace(value, "[redacted]")
    message = re.sub(
        r"(?i)(postgres(?:ql)?(?:\+[a-z0-9_]+)?://)[^\s/@]+:[^\s/@]+@",
        r"\1[redacted]@",
        message,
    )
    message = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[email]", message)
    return {"type": type(exc).__name__, "message": message}


def safe_http_error_detail(response: httpx.Response) -> str | list[dict[str, str]] | None:
    """Record validation messages without retaining submitted values or response bodies."""
    try:
        payload = response.json()
    except (ValueError, json.JSONDecodeError):
        return None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, str):
        return safe_error(RuntimeError(detail))["message"][:500]
    if isinstance(detail, list):
        sanitized: list[dict[str, str]] = []
        for item in detail[:10]:
            if not isinstance(item, dict):
                continue
            parts = item.get("loc", [])
            location = ".".join(str(part)[:80] for part in parts if isinstance(part, (str, int))) if isinstance(parts, list) else ""
            message = item.get("msg")
            error_type = item.get("type")
            sanitized.append({
                "location": location[:240],
                "message": safe_error(RuntimeError(str(message)))["message"][:300] if message else "Validation failed.",
                "type": str(error_type)[:120] if error_type else "validation_error",
            })
        return sanitized
    return None


def route_name(path: str) -> str:
    route = path.split("?", 1)[0]
    return re.sub(r"/-?\d+(?=/|$)", "/{id}", route)


def timeout_for(method: str, path: str) -> httpx.Timeout:
    route = route_name(path)
    method = method.upper()
    if route in {"/api/stats", "/api/opportunities/page", "/api/resume-studio/analysis",
                 "/api/best-resume/analysis"}:
        return SCORING_TIMEOUT
    if method == "POST" and route in {"/api/resume-studio/resumes", "/api/best-resume/versions"}:
        return DOCUMENT_TIMEOUT
    return NORMAL_TIMEOUT


def timeout_payload(timeout: httpx.Timeout) -> dict[str, float | None]:
    return {name: getattr(timeout, name) for name in ("connect", "read", "write", "pool")}


def selected_sizes(mode: str, configured: str) -> list[int]:
    if mode == "smoke":
        return [1412]
    return [int(item) for item in configured.split(",")]


def public_opportunity_api_id(database_id: int) -> int:
    """Public catalog IDs use the negative namespace to distinguish private jobs."""
    return -int(database_id)


def owner_progress_snapshot(database_engine, owners: tuple[str, ...]) -> dict[str, dict[str, int]]:
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session
    from app.models import PublicOpportunityEvaluation

    with Session(database_engine) as db:
        rows = db.execute(select(
            PublicOpportunityEvaluation.owner_user_id,
            func.count(PublicOpportunityEvaluation.id),
            func.count(PublicOpportunityEvaluation.id).filter(PublicOpportunityEvaluation.job_id.is_not(None)),
        ).group_by(PublicOpportunityEvaluation.owner_user_id)).all()
    progress = {owner: {"evaluations": total, "private": private} for owner, total, private in rows}
    return {owner: progress.get(owner, {"evaluations": 0, "private": 0}) for owner in owners}


def update_private_benchmark_job(database_engine, job_id: int) -> None:
    from sqlalchemy.orm import Session
    from app.models import Job

    with Session(database_engine) as db:
        job = db.get(Job, job_id)
        if job is None:
            raise RuntimeError("Synthetic private benchmark opportunity disappeared.")
        job.description = "Synthetic opportunity version change after initial evaluation."
        db.commit()


def persist_report(report: dict) -> None:
    with _REPORT_WRITE_LOCK:
        destination_value = report.get("report_path")
        if not destination_value:
            return
        destination = Path(destination_value)
        destination.parent.mkdir(parents=True, exist_ok=True)
        payload = {key: value for key, value in report.items() if key != "report_path"}
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=destination.parent,
                                         prefix=f".{destination.name}.", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(json.dumps(payload, indent=2))
        temporary.replace(destination)


def request(
    client: httpx.Client,
    path: str,
    headers: dict[str, str] | None,
    *,
    method: str = "GET",
    report: dict | None = None,
    json_body: dict | None = None,
    timeout_override: httpx.Timeout | None = None,
) -> tuple[httpx.Response, float]:
    timeout = timeout_override or timeout_for(method, path)
    started = time.perf_counter()
    attempt = {
        "method": method.upper(), "route": route_name(path), "started_at": datetime.now(timezone.utc).isoformat(),
        "timeout_seconds": timeout_payload(timeout), "status": "in_flight",
    }
    if report is not None:
        report.setdefault("requests", []).append(attempt)
        report["active_request"] = attempt
        persist_report(report)
    try:
        response = client.request(method, f"{BASE_URL}{path}", headers=headers, timeout=timeout, json=json_body)
    except httpx.RequestError as exc:
        attempt.update({"status": "timeout" if isinstance(exc, httpx.TimeoutException) else "request_error",
                        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                        "error_type": type(exc).__name__})
        if report is not None:
            report["failed_request"] = {"method": attempt["method"], "route": attempt["route"],
                                        "timeout_seconds": attempt["timeout_seconds"], "error_type": attempt["error_type"]}
            report.pop("active_request", None)
            record_last_measurement(report)
            persist_report(report)
        raise
    elapsed = time.perf_counter() - started
    attempt.update({"status": response.status_code, "duration_ms": round(elapsed * 1000, 1),
                    "request_id": response.headers.get("x-request-id")})
    if response.status_code >= 400:
        detail = safe_http_error_detail(response)
        if detail is not None:
            attempt["error_detail"] = detail
        if report is not None:
            report["failed_request"] = {
                "method": attempt["method"], "route": attempt["route"],
                "status": response.status_code, "error_detail": detail,
            }
    if report is not None:
        failed = report.get("failed_request")
        if (
            failed
            and failed.get("method") == attempt["method"]
            and failed.get("route") == attempt["route"]
            and response.status_code < 400
        ):
            report.pop("failed_request", None)
        report.pop("active_request", None)
        persist_report(report)
    return response, elapsed


def check_scale(size: int, expected: dict[str, int], report: dict) -> dict:
    results = {"size": size, "endpoints": {}, "max_memory_mib": memory_mib()}
    report["scale"].append(results)
    with httpx.Client() as client:
        for path, key in (("/api/stats", "stats"), ("/api/opportunities/page?country=Mexico&page_size=24", "mexico"),
                          ("/api/opportunities/page?q=Guadalajara&country=Mexico&page_size=24", "guadalajara"),
                          ("/api/opportunities/page?country=United%20States&page_size=24", "united_states"),
                          ("/api/opportunities/page?country=Canada&page_size=24", "canada"),
                          ("/api/opportunities/page?program_type=Research%20Internship&page_size=24", "research")):
            response, elapsed = request(client, path, identity_headers(EMAIL_A, OWNER_A), report=report)
            if response.status_code != 200:
                report["failed_request"] = {
                    "method": "GET",
                    "route": path.split("?", 1)[0],
                    "status": response.status_code,
                    "timeout_seconds": timeout_payload(timeout_for("GET", path)),
                    "request_id": response.headers.get("x-request-id"),
                }
                record_last_measurement(report)
                persist_report(report)
                raise RuntimeError(f"Isolated {key} request failed with {response.status_code}.")
            data = response.json()
            results["endpoints"][key] = {"latency_ms": round(elapsed * 1000, 1), "request_id": response.headers.get("x-request-id")}
            results["max_memory_mib"] = max(results["max_memory_mib"], memory_mib())
            record_last_measurement(report)
            if key == "stats":
                summary = data["opportunity_catalog"]
                private_count = 2  # Owner A has one unique private job plus one public duplicate.
                shared_count = size - 1  # The matching public posting is removed from this owner's shared set.
                expected_unique = private_count + shared_count
                if summary["total_unique"] != expected_unique or summary["by_country"].get("Mexico") != expected["Mexico"]:
                    raise RuntimeError(
                        f"Summary mismatch at size {size}: unique={summary['total_unique']} "
                        f"(expected {expected_unique}), Mexico={summary['by_country'].get('Mexico')} "
                        f"(expected {expected['Mexico']})."
                    )
                if summary["private_unique"] != private_count or summary["shared_unique"] != shared_count:
                    raise RuntimeError(f"Public/private opportunity identity counts mismatch at size {size}.")
                if summary["guadalajara_zmg"] != expected["Guadalajara ZMG"]:
                    raise RuntimeError(f"Guadalajara ZMG mismatch at size {size}.")
                if summary["public_verified_open"] != expected["verified_open"]:
                    raise RuntimeError(f"Verified-open count mismatch at size {size}.")
            elif key in {"mexico", "guadalajara", "united_states", "canada"}:
                expected_count = expected["Mexico"] if key == "mexico" else expected["Guadalajara ZMG"] if key == "guadalajara" else expected["United States"] if key == "united_states" else expected["Canada"]
                if data["total"] != expected_count:
                    raise RuntimeError(f"{key} total {data['total']} != expected {expected_count} at size {size}.")
            elif key == "research" and data["total"] != expected["research"]:
                raise RuntimeError(f"Research total {data['total']} != expected {expected['research']} at size {size}.")
        shared_scoring_query = f"/api/opportunities/page?q=Synthetic%20Opportunity%201&country=Mexico&page_size=1"
        first, first_elapsed = request(client, shared_scoring_query, identity_headers(EMAIL_A, OWNER_A), report=report)
        second, second_elapsed = request(client, shared_scoring_query, identity_headers(EMAIL_B, OWNER_B), report=report)
        if first.status_code != 200 or second.status_code != 200:
            raise RuntimeError("Profile-specific scoring request failed.")
        expected_evaluations = size * len(BENCHMARK_USERS) + len(BENCHMARK_USERS)
        batch_limit = max(1, (expected_evaluations + 99) // 100 + 1)
        worker_started = time.perf_counter()
        worker_result = {"owners": 0, "stale": 0, "queued": 0, "claimed": 0, "completed": 0, "retried": 0, "failed": 0}
        for _round in range(3):
            worker_output = run([
                "docker", "exec", "--workdir", "/app", BACKEND_NAME,
                "python", "-m", "scripts.process_public_opportunity_evaluations",
                "--batch-size", "100", "--max-batches", str(batch_limit),
                "--enqueue-max-jobs", "20000",
            ])
            current_batch = json.loads(worker_output)
            for key in worker_result:
                worker_result[key] += current_batch.get(key, 0)
            if worker_result["completed"] >= expected_evaluations and not worker_result["failed"]:
                break
        if worker_result.get("completed") != expected_evaluations or worker_result.get("failed"):
            raise RuntimeError(f"Persistent evaluation batch did not finish the isolated fixture: {worker_result}")
        worker_seconds = max(0.001, time.perf_counter() - worker_started)
        results["evaluation_throughput_per_minute"] = round(worker_result["completed"] * 60 / worker_seconds, 1)
        results["persistent_evaluation_batch"] = worker_result
        progress = owner_progress_snapshot(engine, tuple(owner for owner, _email in BENCHMARK_USERS))
        if any(progress.get(owner, {}).get("evaluations") != size + 1 for owner, _email in BENCHMARK_USERS):
            raise RuntimeError(f"Per-user scoring progress did not converge fairly: {progress}")
        results["owner_progress"] = progress
        noop_output = run([
            "docker", "exec", "--workdir", "/app", BACKEND_NAME,
            "python", "-m", "scripts.process_public_opportunity_evaluations",
            "--batch-size", "100", "--max-batches", str(batch_limit), "--no-enqueue",
        ])
        noop_result = json.loads(noop_output)
        if noop_result.get("claimed") != 0 or noop_result.get("completed") != 0 or noop_result.get("failed"):
            raise RuntimeError(f"Unchanged evaluations were recalculated by an idempotent batch: {noop_result}")
        results["unchanged_evaluation_batch"] = noop_result
        first, first_elapsed = request(client, shared_scoring_query, identity_headers(EMAIL_A, OWNER_A), report=report)
        second, second_elapsed = request(client, shared_scoring_query, identity_headers(EMAIL_B, OWNER_B), report=report)
        if first.status_code != 200 or second.status_code != 200:
            raise RuntimeError("Persisted profile-specific scoring request failed.")
        first_items = {item["id"]: item for item in first.json().get("items", [])}
        second_items = {item["id"]: item for item in second.json().get("items", [])}
        same_opportunities = first_items.keys() & second_items.keys()
        if len(same_opportunities) != 1:
            raise RuntimeError("Scoring regression did not select exactly one shared opportunity identity for both profiles.")
        opportunity_id = same_opportunities.pop()
        first_score = first_items[opportunity_id]["fit_score"]
        second_score = second_items[opportunity_id]["fit_score"]
        if first_score == second_score:
            raise RuntimeError("Controlled profiles unexpectedly received identical scores for the same opportunity.")
        results["profile_scores"] = {
            "same_opportunity_id": opportunity_id,
            "owner_a": first_score,
            "owner_b": second_score,
            "owner_a_cold_or_warm_latency_ms": round(first_elapsed * 1000, 1),
            "owner_b_cold_or_warm_latency_ms": round(second_elapsed * 1000, 1),
        }
        persistence_query = (
            f"/api/opportunities/page?q=Synthetic%20Opportunity%20{size - 1}&country=Europe&page_size=1"
        )
        score_snapshots = []
        for owner, email in BENCHMARK_USERS:
            response, _ = request(client, persistence_query, identity_headers(email, owner), report=report)
            items = response.json().get("items", []) if response.status_code == 200 else []
            if len(items) != 1 or items[0].get("fit_score") is None:
                raise RuntimeError("Persisted score snapshot opportunity was not available for both profiles.")
            score_snapshots.append({"id": items[0]["id"], "score": items[0]["fit_score"]})
        if len({item["id"] for item in score_snapshots}) != 1:
            raise RuntimeError("Score persistence snapshot did not select one shared opportunity for both profiles.")
        results["score_persistence_snapshot"] = {
            "opportunity_id": score_snapshots[0]["id"],
            "owner_a": score_snapshots[0]["score"],
            "owner_b": score_snapshots[1]["score"],
            "owner_c": score_snapshots[2]["score"],
        }
        private_scores: dict[str, int] = {}
        duplicate_counts: dict[str, int] = {}
        for owner, email in BENCHMARK_USERS:
            private_response, _ = request(
                client,
                "/api/opportunities/page?q=Synthetic%20Private%20Robotics%20Internship&page_size=5",
                identity_headers(email, owner), report=report,
            )
            private_items = private_response.json().get("items", []) if private_response.status_code == 200 else []
            private_item = next((item for item in private_items if item.get("id") == expected["private_job_ids"][owner]), None)
            if private_item is None or private_item.get("fit_score") is None:
                raise RuntimeError(f"Private evaluation was not current for {owner}.")
            private_scores[owner] = private_item["fit_score"]
            duplicate_response, _ = request(
                client,
                "/api/opportunities/page?q=Robotics%20Embedded%20Internship&page_size=5",
                identity_headers(email, owner), report=report,
            )
            duplicate_items = duplicate_response.json().get("items", []) if duplicate_response.status_code == 200 else []
            duplicate_counts[owner] = sum(item.get("official_url") == f"https://example.test/opportunities/{size}/0" for item in duplicate_items)
            if duplicate_counts[owner] != 1:
                raise RuntimeError(f"Public/private duplicate was not collapsed for {owner}.")
        results["private_scores"] = private_scores
        results["public_private_deduplication"] = duplicate_counts

        # Exercise both profile invalidation paths with the same signed local fixture identity.
        profile_response, _ = request(client, "/api/profile", identity_headers(EMAIL_A, OWNER_A), report=report)
        resume_response, _ = request(client, "/api/resume-profile", identity_headers(EMAIL_A, OWNER_A), report=report)
        if profile_response.status_code != 200 or resume_response.status_code != 200:
            raise RuntimeError("Synthetic profile fixtures were unavailable for invalidation probes.")
        changed_profile = profile_response.json()
        changed_profile["skills"] = list(dict.fromkeys([*(changed_profile.get("skills") or []), "Synthetic Profile Change"]))
        changed_resume = resume_response.json()
        changed_resume["projects_json"] = [*(changed_resume.get("projects_json") or []), {
            "name": "Synthetic ResumeProfile Invalidation", "technologies": ["Python"],
            "bullets": ["Synthetic benchmark only."],
        }]
        profile_update, profile_latency = request(
            client, "/api/profile", identity_headers(EMAIL_A, OWNER_A), method="PUT", json_body=changed_profile, report=report,
        )
        resume_update, resume_latency = request(
            client, "/api/resume-profile", identity_headers(EMAIL_A, OWNER_A), method="PUT", json_body=changed_resume, report=report,
        )
        if profile_update.status_code != 200 or resume_update.status_code != 200:
            raise RuntimeError("Profile or ResumeProfile invalidation update failed in isolated benchmark.")
        profile_worker_started = time.perf_counter()
        invalidation_result = {"owners": 0, "stale": 0, "queued": 0, "claimed": 0, "completed": 0, "retried": 0, "failed": 0}
        expected_profile_regenerations = size + 1
        # enqueue_all_owners applies its 20,000-job budget fairly across all
        # users. At 10,000 catalog rows, the changed owner's invalidations can
        # span multiple bounded invocations; keep draining until its complete
        # public/private slice has converged, or fail after a finite retry.
        for _round in range(3):
            invalidation_output = run([
                "docker", "exec", "--workdir", "/app", BACKEND_NAME,
                "python", "-m", "scripts.process_public_opportunity_evaluations",
                "--batch-size", "100", "--max-batches", str(batch_limit), "--enqueue-max-jobs", "20000",
            ])
            current_invalidation = json.loads(invalidation_output)
            for key in invalidation_result:
                invalidation_result[key] += current_invalidation.get(key, 0)
            if invalidation_result["completed"] >= expected_profile_regenerations and not invalidation_result["failed"]:
                break
        profile_worker_seconds = max(0.001, time.perf_counter() - profile_worker_started)
        if invalidation_result.get("completed", 0) < expected_profile_regenerations or invalidation_result.get("failed"):
            raise RuntimeError(f"Profile changes did not regenerate durable scores: {invalidation_result}")
        refreshed_profile_scores = []
        for owner, email in BENCHMARK_USERS:
            refreshed, _ = request(
                client, shared_scoring_query, identity_headers(email, owner), report=report,
            )
            refreshed_items = refreshed.json().get("items", []) if refreshed.status_code == 200 else []
            if len(refreshed_items) != 1 or refreshed_items[0].get("fit_score") is None:
                raise RuntimeError(f"Profile invalidation did not converge to a current score for {owner}.")
            refreshed_profile_scores.append({
                "owner": owner,
                "opportunity_id": refreshed_items[0]["id"],
                "score": refreshed_items[0]["fit_score"],
            })
        results["profile_invalidation"] = {
            "profile_update_latency_ms": round(profile_latency * 1000, 1),
            "resume_profile_update_latency_ms": round(resume_latency * 1000, 1),
            "worker_duration_ms": round(profile_worker_seconds * 1000, 1),
            "worker_evaluations_per_minute": round(
                invalidation_result.get("completed", 0) * 60 / profile_worker_seconds, 1
            ),
            "current_public_scores_by_owner": refreshed_profile_scores,
            "worker": invalidation_result,
        }
        private_job_id = expected["private_job_ids"][OWNER_A]
        update_private_benchmark_job(engine, private_job_id)
        current_private, _ = request(
            client,
            "/api/opportunities/page?q=Synthetic%20Private%20Robotics%20Internship&page_size=1",
            identity_headers(EMAIL_A, OWNER_A), report=report,
        )
        private_rebuild = run([
            "docker", "exec", "--workdir", "/app", BACKEND_NAME,
            "python", "-m", "scripts.process_public_opportunity_evaluations",
            "--batch-size", "100", "--max-batches", "2", "--enqueue-max-jobs", "100",
        ])
        private_rebuild_result = json.loads(private_rebuild)
        if current_private.status_code != 200 or private_rebuild_result.get("completed", 0) < 1:
            raise RuntimeError(f"Private opportunity change did not converge through the worker: {private_rebuild_result}")
        results["private_opportunity_invalidation"] = private_rebuild_result
        if size == 10000:
            from sqlalchemy.orm import Session

            incremental = PublicOpportunity(
                source_key="synthetic-memory-soak-incremental",
                external_key=f"incremental-{size}",
                company="Synthetic Incremental Company",
                title="Synthetic Incremental Firmware Internship",
                description="Synthetic test only. Required skills: Python, robotics, embedded systems.",
                location="Guadalajara, Jalisco, Mexico",
                country="Mexico",
                category="research",
                official_url=f"https://example.test/opportunities/{size}/incremental",
                status="unknown",
                evidence_source="",
                evidence_url="",
                payload_hash=hashlib.sha256(f"incremental-{size}".encode()).hexdigest(),
            )
            with Session(engine) as db:
                db.add(incremental)
                db.commit()
                db.refresh(incremental)
                incremental_id = incremental.id
            incremental_query = (
                "/api/opportunities/page?q=Synthetic%20Incremental%20Firmware%20Internship"
                "&program_type=Research%20Internship&page_size=1"
            )
            for owner, email in BENCHMARK_USERS:
                queued_response, _ = request(client, incremental_query, identity_headers(email, owner), report=report)
                if queued_response.status_code != 200 or not queued_response.json().get("items"):
                    raise RuntimeError("New opportunity did not enter the per-profile evaluation path.")
            incremental_output = run([
                "docker", "exec", "--workdir", "/app", BACKEND_NAME,
                "python", "-m", "scripts.process_public_opportunity_evaluations",
                # Use the normal bounded owner sweep. A budget of 3 alternates
                # public/private work per owner and can select zero public rows.
                "--batch-size", "10", "--max-batches", "1", "--enqueue-max-jobs", "20000",
            ])
            incremental_result = json.loads(incremental_output)
            if incremental_result.get("completed") != len(BENCHMARK_USERS) or incremental_result.get("failed"):
                raise RuntimeError(f"New opportunity was not evaluated incrementally for all profiles: {incremental_result}")
            incremental_scores = []
            expected_api_id = public_opportunity_api_id(incremental_id)
            returned_api_ids = []
            for owner, email in BENCHMARK_USERS:
                evaluated, _ = request(client, incremental_query, identity_headers(email, owner), report=report)
                items = evaluated.json().get("items", []) if evaluated.status_code == 200 else []
                returned_api_ids.append(items[0].get("id") if len(items) == 1 else None)
                if len(items) != 1 or items[0].get("id") != expected_api_id:
                    raise RuntimeError(
                        "Incremental evaluation returned an unexpected public opportunity identity: "
                        f"expected_api_id={expected_api_id}, returned_api_ids={returned_api_ids}."
                    )
                incremental_scores.append(items[0].get("fit_score"))
            results["incremental_evaluation"] = {
                "new_opportunity_database_id": incremental_id,
                "new_opportunity_api_id": expected_api_id,
                "returned_api_ids": returned_api_ids,
                "completed": incremental_result["completed"],
                "owner_a_score": incremental_scores[0],
                "owner_b_score": incremental_scores[1],
            }
        favorite_a, _ = request(client, "/api/opportunities/page?favorite=true&page_size=5", identity_headers(EMAIL_A, OWNER_A), report=report)
        favorite_b, _ = request(client, "/api/opportunities/page?favorite=true&page_size=5", identity_headers(EMAIL_B, OWNER_B), report=report)
        favorite_c, _ = request(client, "/api/opportunities/page?favorite=true&page_size=5", identity_headers(EMAIL_C, OWNER_C), report=report)
        if (favorite_a.status_code != 200 or favorite_b.status_code != 200 or favorite_c.status_code != 200
                or favorite_a.json()["total"] < 1 or favorite_b.json()["total"] != 1 or favorite_c.json()["total"] != 1):
            raise RuntimeError("Shared catalog favorite isolation failed.")
        results["favorite_isolation"] = "passed"
        note_update, _ = request(
            client, "/api/opportunities/-1", identity_headers(EMAIL_A, OWNER_A), method="PUT", report=report,
            json_body={
                "program": "Robotics Embedded Internship",
                "organization": "Synthetic Company 0",
                "official_url": f"https://example.test/opportunities/{size}/0",
                "notes": "synthetic owner A note",
            },
        )
        owner_b_view, _ = request(client, "/api/opportunities/page?q=Robotics%20Embedded%20Internship&page_size=1", identity_headers(EMAIL_B, OWNER_B), report=report)
        if note_update.status_code != 200 or owner_b_view.status_code != 200 or owner_b_view.json()["items"][0].get("notes"):
            raise RuntimeError("Shared catalog notes were not isolated by user.")
        applied, _ = request(client, "/api/opportunities/-1/applied", identity_headers(EMAIL_A, OWNER_A), method="POST", report=report)
        apps_a, _ = request(client, "/api/applications", identity_headers(EMAIL_A, OWNER_A), report=report)
        apps_b, _ = request(client, "/api/applications", identity_headers(EMAIL_B, OWNER_B), report=report)
        apps_c, _ = request(client, "/api/applications", identity_headers(EMAIL_C, OWNER_C), report=report)
        if (applied.status_code != 200 or apps_a.status_code != 200 or apps_b.status_code != 200 or apps_c.status_code != 200
                or len(apps_a.json()) != 2 or apps_b.json() or apps_c.json()):
            raise RuntimeError("Shared opportunity application isolation failed.")
        results["notes_and_applications_isolation"] = "passed"
        with ThreadPoolExecutor(max_workers=len(BENCHMARK_USERS)) as pool:
            futures = [
                pool.submit(
                    request,
                    client,
                    "/api/opportunities/page?country=Mexico&page_size=12",
                    identity_headers(email, owner),
                    report=report,
                )
                for owner, email in BENCHMARK_USERS
            ]
            concurrent_results = [future.result() for future in futures]
        concurrent = [response for response, _elapsed in concurrent_results]
        if any(response.status_code != 200 for response in concurrent):
            raise RuntimeError("Concurrent requests for different users failed.")
        results["concurrent_users"] = "passed"
        for path in ("/api/resume-studio/analysis?profile_id=general", "/api/best-resume/analysis"):
            response, _ = request(client, path, identity_headers(EMAIL_A, OWNER_A), report=report)
            if response.status_code != 200:
                raise RuntimeError(f"Synthetic user feature probe failed for {path.split('?')[0]} with {response.status_code}.")
        results["resume_studio_best_resume_applications"] = "passed"
        if size == 1412:
            studio, _ = request(client, "/api/resume-studio/resumes", identity_headers(EMAIL_A, OWNER_A), method="POST", report=report)
            studio_pdf_url = studio.json().get("pdf_url") if studio.status_code == 200 else None
            studio_pdf = None
            if studio_pdf_url:
                studio_pdf, _ = request(client, studio_pdf_url, identity_headers(EMAIL_A, OWNER_A), report=report)
            if not studio_pdf or studio_pdf.status_code != 200 or not studio_pdf.content.startswith(b"%PDF"):
                raise RuntimeError("Synthetic Resume Studio PDF generation/download failed.")

            best, _ = request(client, "/api/best-resume/versions", identity_headers(EMAIL_A, OWNER_A), method="POST", report=report)
            if best.status_code != 200:
                raise RuntimeError(f"Synthetic Best Resume generation failed with {best.status_code}.")
            deadline = time.monotonic() + 120
            best_version = best.json()
            while best_version.get("status") in {"queued", "generating"} and time.monotonic() < deadline:
                time.sleep(1)
                history, _ = request(client, "/api/best-resume/versions", identity_headers(EMAIL_A, OWNER_A), report=report)
                if history.status_code != 200 or not history.json():
                    raise RuntimeError("Synthetic Best Resume generation history is unavailable.")
                best_version = history.json()[0]
            report["best_resume_generation"] = {"status": best_version.get("status")}
            if best_version.get("status") != "compiled" or not best_version.get("pdf_url"):
                generation_error = best_version.get("generation_error")
                details = ""
                if generation_error:
                    sanitized_error = safe_error(
                        RuntimeError(str(generation_error))
                    )
                    report["best_resume_generation"]["error"] = sanitized_error
                    details = f"; {sanitized_error['message']}"
                persist_report(report)
                raise RuntimeError(
                    f"Synthetic Best Resume generation ended with {best_version.get('status') or 'unknown'}{details}."
                )
            best_pdf, _ = request(client, best_version["pdf_url"], identity_headers(EMAIL_A, OWNER_A), report=report)
            if best_pdf.status_code != 200 or not best_pdf.content.startswith(b"%PDF"):
                raise RuntimeError("Synthetic Best Resume PDF download failed.")
            results["resume_studio_and_best_resume_pdf"] = "passed"
        results["max_memory_mib"] = max(results["max_memory_mib"], memory_mib())
    results["container_peak_mib"] = container_peak_mib()
    if results["container_peak_mib"] is not None and results["container_peak_mib"] >= 400:
        raise RuntimeError(f"512 MiB container peak target failed: {results['container_peak_mib']:.1f} MiB >= 400 MiB.")
    if results["max_memory_mib"] >= 400:
        raise RuntimeError(f"512 MiB container peak target failed: {results['max_memory_mib']:.1f} MiB >= 400 MiB.")
    return results


def run_soak(minutes: int, report: dict) -> None:
    deadline = time.monotonic() + minutes * 60
    samples: list[float] = []
    cycle = 0
    country_paths = ("Mexico", "United%20States", "Canada")
    while time.monotonic() < deadline:
        owner, email = BENCHMARK_USERS[cycle % len(BENCHMARK_USERS)]
        with httpx.Client() as client:
            for path in ("/api/stats", f"/api/opportunities/page?country={country_paths[cycle % 3]}&page_size=24", "/api/jobs?page_size=10"):
                response, _ = request(client, path, identity_headers(email, owner), report=report)
                if response.status_code != 200:
                    raise RuntimeError(f"Soak request failed: status={response.status_code}, route={path.split('?')[0]}.")
                samples.append(memory_mib())
                record_last_measurement(report)
        cycle += 1
        time.sleep(min(30, max(0, deadline - time.monotonic())))
    if not samples:
        raise RuntimeError("Soak did not issue any requests.")
    inspection = json.loads(run(["docker", "inspect", BACKEND_NAME]))[0]
    state = inspection["State"]
    report["soak"] = {
        "minutes": minutes,
        "cycles": cycle,
        "requests": cycle * 3,
        "memory_samples": len(samples),
        "memory_min_mib": round(min(samples), 1),
        "memory_max_mib": round(max(samples), 1),
        "container_peak_mib": round(container_peak_mib(), 1) if container_peak_mib() is not None else None,
        "container_restart_count": inspection["RestartCount"],
        "oom_killed": state.get("OOMKilled", False),
    }
    peak = container_peak_mib()
    if max(samples) >= 300 or (peak is not None and peak >= 400) or inspection["RestartCount"] != 0 or state.get("OOMKilled", False):
        raise RuntimeError("Soak target failed: sustained sample >=300 MiB or container restart/OOM occurred.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--sizes", default="1412,5000,10000")
    parser.add_argument("--soak-minutes", type=int, default=30)
    parser.add_argument("--mode", choices=("smoke", "full"), default="full")
    parser.add_argument("--report", default="memory-soak-results.json")
    args = parser.parse_args()
    report: dict = {
        "database": "isolated PostgreSQL service",
        "container_memory_limit_mib": 512,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "status": "running",
        "phase": "initialize",
        "scale": [],
        "requests": [],
        "http_telemetry": [],
        "sanitized_container_logs": [],
        "report_path": args.report,
        "mode": args.mode,
    }
    exit_code = 0
    try:
        sizes = selected_sizes(args.mode, args.sizes)
        for size in sizes:
            report["phase"] = f"seed:{size}"
            report["active_size"] = size
            expected = seed_database(size)
            report["phase"] = f"start_backend:{size}"
            if report.get("container_diagnostics"):
                capture_container_diagnostics(report, f"before_start:{size}")
            start_backend(args.image, report=report)
            report["phase"] = f"scale:{size}"
            check_scale(size, expected, report)
            capture_container_diagnostics(report, f"after_scale:{size}")
            report.pop("active_size", None)
        if args.mode == "full":
            report["phase"] = "soak"
            run_soak(args.soak_minutes, report)
        else:
            report["smoke"] = {"status": "passed", "size": sizes[0]}
        report["phase"] = "restart"
        run(["docker", "restart", BACKEND_NAME])
        deadline = time.monotonic() + 120
        with httpx.Client() as client:
            health_timeout = httpx.Timeout(connect=1.0, read=2.0, write=2.0, pool=1.0)
            while time.monotonic() < deadline:
                try:
                    health_response, _ = request(client, "/health", {}, report=report, timeout_override=health_timeout)
                    if health_response.status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(1)
            restarted, elapsed = request(client, "/api/stats", identity_headers(EMAIL_A, OWNER_A), report=report)
        expected_final_size = sizes[-1] + 1 + (1 if sizes[-1] == 10000 else 0)
        if restarted.status_code != 200 or restarted.json()["opportunity_catalog"]["total_unique"] != expected_final_size:
            raise RuntimeError("Persistent PostgreSQL catalog did not survive full backend restart.")
        persisted_scores = report["scale"][-1]["score_persistence_snapshot"]
        score_query = (
            f"/api/opportunities/page?q=Synthetic%20Opportunity%20{sizes[-1] - 1}"
            "&country=Europe&page_size=1"
        )
        after_restart = []
        observed_scores = []
        with httpx.Client() as client:
            for owner, email in BENCHMARK_USERS[:2]:
                response, _ = request(client, score_query, identity_headers(email, owner), report=report)
                items = response.json().get("items", []) if response.status_code == 200 else []
                observed_scores.append({
                    "status": response.status_code,
                    "ids": [item.get("id") for item in items[:3]],
                    "scores": [item.get("fit_score") for item in items[:3]],
                })
                if len(items) != 1 or items[0].get("id") != persisted_scores["opportunity_id"]:
                    report["restart_score_check"] = {
                        "expected_opportunity_id": persisted_scores["opportunity_id"],
                        "observed": observed_scores,
                    }
                    persist_report(report)
                    raise RuntimeError(
                        f"Profile-specific score identity did not persist across backend restart: {report['restart_score_check']}."
                    )
                after_restart.append(items[0].get("fit_score"))
        if len(after_restart) != 2 or any(score is None for score in after_restart):
            report["restart_score_check"] = {
                "expected_scores": [persisted_scores["owner_a"], persisted_scores["owner_b"]],
                "observed": observed_scores,
            }
            persist_report(report)
            raise RuntimeError(f"Profile-specific public scores were unavailable after backend restart: {report['restart_score_check']}.")
        private_restart = []
        with httpx.Client() as client:
            third_owner, third_email = BENCHMARK_USERS[2]
            third_response, _ = request(
                client, score_query, identity_headers(third_email, third_owner), report=report,
            )
            third_items = third_response.json().get("items", []) if third_response.status_code == 200 else []
            if len(third_items) != 1 or third_items[0].get("fit_score") is None:
                raise RuntimeError("Third user's public score did not persist across backend restart.")
            for owner, email in BENCHMARK_USERS:
                response, _ = request(
                    client,
                    "/api/opportunities/page?q=Synthetic%20Private%20Robotics%20Internship&page_size=5",
                    identity_headers(email, owner), report=report,
                )
                items = response.json().get("items", []) if response.status_code == 200 else []
                private_item = next((item for item in items if item.get("id") == expected["private_job_ids"][owner]), None)
                private_restart.append({"owner": owner, "status": response.status_code,
                                        "score": private_item.get("fit_score") if private_item else None})
        if any(item["status"] != 200 or item["score"] is None for item in private_restart):
            raise RuntimeError(f"Private evaluations did not persist across restart: {private_restart}")
        report["restart"] = {"status": "passed", "cold_summary_ms": round(elapsed * 1000, 1), "memory_mib": round(memory_mib(), 1)}
        report["restart"]["persistent_scores"] = "passed"
        report["restart"]["persistent_private_scores"] = private_restart
        capture_container_diagnostics(report, "before_cleanup")
        report["status"] = "passed"
        report["phase"] = "complete"
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = safe_error(exc)
        capture_container_diagnostics(report, report.get("phase", "unknown"))
        exit_code = 1
    finally:
        record_last_measurement(report)
        try:
            capture_container_diagnostics(report, "before_container_removal")
            run(["docker", "rm", "-f", BACKEND_NAME], check=False)
            report["cleanup"] = {"container_removed": True}
        except Exception as exc:
            report["cleanup"] = {"container_removed": False, "error": safe_error(exc)}
            exit_code = 1
        report["completed_at"] = datetime.now(timezone.utc).isoformat()
        try:
            report.pop("report_path", None)
            output = json.dumps(report, indent=2)
            destination = Path(args.report)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(output, encoding="utf-8")
            print(output)
        except OSError as exc:
            print(f"Could not write benchmark report: {safe_error(exc)['message']}", file=sys.stderr)
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
