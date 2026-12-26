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
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from app.core.config import settings
from app.db.session import Base, engine
from app.models import AuthorizedAccount, PublicOpportunity, PublicOpportunityTracking, ResumeProfile, UserProfile

BACKEND_NAME = "internship-radar-memory-soak"
BASE_URL = "http://127.0.0.1:18080"
OWNER_A = "memory-soak-owner-a"
OWNER_B = "memory-soak-owner-b"
EMAIL_A = "memory-a@example.test"
EMAIL_B = "memory-b@example.test"
TEST_SECRET = "isolated-memory-soak-signing-secret"
TEST_INTERNAL_SECRET = "isolated-memory-soak-internal-secret"
TEST_TOKEN_TTL_SECONDS = 90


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


def synthetic_profile(owner: str, *, skills: list[str]) -> tuple[UserProfile, ResumeProfile]:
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
        projects=[{"name": "Synthetic Embedded Project", "details": "Public test-only project."}],
        preferred_roles=["Robotics Intern"],
    )
    resume = ResumeProfile(
        user_id=owner,
        full_name="Synthetic Memory Candidate",
        email="synthetic@example.test",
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
        projects_json=[
            {"name": "Synthetic Embedded Control System", "technologies": ["C++", "Python", "Robotics", "Control Systems"], "bullets": ["Built a synthetic test controller.", "Validated simulated system behavior."]},
            {"name": "Synthetic Research Data Pipeline", "technologies": ["Python", "Data Analysis"], "bullets": ["Processed synthetic research records.", "Added repeatable validation checks."]},
        ],
    )
    return profile, resume


def seed_database(size: int) -> dict[str, int]:
    safe_database_guard()
    Base.metadata.drop_all(engine)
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
    profile_b, resume_b = synthetic_profile(OWNER_B, skills=["Music History"])
    from sqlalchemy.orm import Session

    with Session(engine) as db:
        db.add_all([
            AuthorizedAccount(user_id=OWNER_A, email=EMAIL_A, provider="google", is_active=True),
            AuthorizedAccount(user_id=OWNER_B, email=EMAIL_B, provider="google", is_active=True),
            profile_a,
            profile_b,
            resume_a,
            resume_b,
        ])
        db.add_all(rows)
        db.flush()
        db.add_all([
            PublicOpportunityTracking(owner_user_id=OWNER_A, public_opportunity_id=rows[0].id, details={"favorite": True, "notes": "synthetic private note"}),
            PublicOpportunityTracking(owner_user_id=OWNER_B, public_opportunity_id=rows[0].id, details={"favorite": False}),
        ])
        db.commit()
    return {**expected, "Guadalajara ZMG": zmg, "total": size, "verified_open": 10, "research": len(range(0, size, 9))}


def identity_headers(email: str, owner: str) -> dict[str, str]:
    now = int(time.time())
    payload = {"v": 1, "sub": owner, "email": email, "iat": now, "exp": now + TEST_TOKEN_TTL_SECONDS,
               "aud": "internship-radar-api", "purpose": "user_request", "nonce": f"soak-{now}-{owner}"}
    encoded = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).rstrip(b"=").decode()
    signature = base64.urlsafe_b64encode(hmac.new(TEST_SECRET.encode(), encoded.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    return {"x-internal-api-secret": TEST_INTERNAL_SECRET, "x-user-identity": f"{encoded}.{signature}"}


def start_backend(image: str) -> None:
    run(["docker", "rm", "-f", BACKEND_NAME], check=False)
    run([
        "docker", "run", "-d", "--name", BACKEND_NAME,
        "--memory=512m", "--memory-swap=512m",
        "--add-host=host.docker.internal:host-gateway",
        "-p", "127.0.0.1:18080:8000",
        "-e", "DATABASE_URL=postgresql+psycopg://postgres:postgres@host.docker.internal:5432/postgres",
        "-e", "ENVIRONMENT=production", "-e", "APP_ACCESS_ENABLED=true",
        "-e", f"INTERNAL_API_SECRET={TEST_INTERNAL_SECRET}",
        "-e", f"USER_IDENTITY_SIGNING_SECRET={TEST_SECRET}",
        "-e", f"PRIMARY_USER_ID={OWNER_A}",
        "-e", f"AUTHORIZED_USER_EMAILS={EMAIL_A},{EMAIL_B}",
        "-e", f'CANDIDATE_ACCOUNT_IDS={{"{EMAIL_B}":"{OWNER_B}"}}',
        "-e", "SCHEDULER_ENABLED=false", "-e", "SEARCH_SCHEDULER_ENABLED=false",
        "-e", "LOCAL_DEVELOPMENT_MODE=false", "-e", "RESUME_GENERATION_GLOBAL_CONCURRENCY=1",
        image,
        "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000",
        "--lifespan", "off", "--limit-concurrency", "4", "--timeout-keep-alive", "5",
    ])
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            response = httpx.get(f"{BASE_URL}/health", timeout=2)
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
    report["last_measurement"] = {
        "phase": report.get("phase", "unknown"),
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "container_current_mib": current,
        "container_peak_mib": peak,
    }


def safe_error(exc: Exception) -> dict[str, str]:
    message = str(exc)[:2000]
    for value in (TEST_SECRET, TEST_INTERNAL_SECRET, EMAIL_A, EMAIL_B, OWNER_A, OWNER_B):
        message = message.replace(value, "[redacted]")
    message = re.sub(
        r"(?i)(postgres(?:ql)?(?:\+[a-z0-9_]+)?://)[^\s/@]+:[^\s/@]+@",
        r"\1[redacted]@",
        message,
    )
    message = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[email]", message)
    return {"type": type(exc).__name__, "message": message}


def request(client: httpx.Client, path: str, headers: dict[str, str]) -> tuple[httpx.Response, float]:
    started = time.perf_counter()
    response = client.get(f"{BASE_URL}{path}", headers=headers, timeout=90)
    return response, time.perf_counter() - started


def check_scale(size: int, expected: dict[str, int], report: dict) -> dict:
    results = {"size": size, "endpoints": {}, "max_memory_mib": memory_mib()}
    with httpx.Client() as client:
        for path, key in (("/api/stats", "stats"), ("/api/opportunities/page?country=Mexico&page_size=24", "mexico"),
                          ("/api/opportunities/page?q=Guadalajara&country=Mexico&page_size=24", "guadalajara"),
                          ("/api/opportunities/page?country=United%20States&page_size=24", "united_states"),
                          ("/api/opportunities/page?country=Canada&page_size=24", "canada"),
                          ("/api/opportunities/page?program_type=Research%20Internship&page_size=24", "research")):
            response, elapsed = request(client, path, identity_headers(EMAIL_A, OWNER_A))
            if response.status_code != 200:
                report["failed_request"] = {
                    "route": path.split("?", 1)[0],
                    "status": response.status_code,
                    "request_id": response.headers.get("x-request-id"),
                }
                record_last_measurement(report)
                raise RuntimeError(f"Isolated {key} request failed with {response.status_code}.")
            data = response.json()
            results["endpoints"][key] = {"latency_ms": round(elapsed * 1000, 1), "request_id": response.headers.get("x-request-id")}
            results["max_memory_mib"] = max(results["max_memory_mib"], memory_mib())
            record_last_measurement(report)
            if key == "stats":
                summary = data["opportunity_catalog"]
                if summary["total_unique"] != size or summary["by_country"].get("Mexico") != expected["Mexico"]:
                    raise RuntimeError(f"Summary mismatch at size {size}.")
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
        first = client.get(f"{BASE_URL}/api/opportunities/page?q=Robotics%20Embedded%20Internship&page_size=1", headers=identity_headers(EMAIL_A, OWNER_A))
        second = client.get(f"{BASE_URL}/api/opportunities/page?q=Robotics%20Embedded%20Internship&page_size=1", headers=identity_headers(EMAIL_B, OWNER_B))
        if first.status_code != 200 or second.status_code != 200:
            raise RuntimeError("Profile-specific scoring request failed.")
        first_score = first.json()["items"][0]["fit_score"]
        second_score = second.json()["items"][0]["fit_score"]
        if first_score == second_score:
            raise RuntimeError("Different synthetic profiles unexpectedly received identical scores.")
        results["profile_scores"] = {"owner_a": first_score, "owner_b": second_score}
        favorite_a = client.get(f"{BASE_URL}/api/opportunities/page?favorite=true&page_size=5", headers=identity_headers(EMAIL_A, OWNER_A))
        favorite_b = client.get(f"{BASE_URL}/api/opportunities/page?favorite=true&page_size=5", headers=identity_headers(EMAIL_B, OWNER_B))
        if favorite_a.status_code != 200 or favorite_b.status_code != 200 or favorite_a.json()["total"] != 1 or favorite_b.json()["total"] != 0:
            raise RuntimeError("Shared catalog favorite isolation failed.")
        results["favorite_isolation"] = "passed"
        note_update = client.put(
            f"{BASE_URL}/api/opportunities/-1",
            headers=identity_headers(EMAIL_A, OWNER_A),
            json={
                "program": "Robotics Embedded Internship",
                "organization": "Synthetic Company 0",
                "official_url": f"https://example.test/opportunities/{size}/0",
                "notes": "synthetic owner A note",
            },
        )
        owner_b_view = client.get(
            f"{BASE_URL}/api/opportunities/page?q=Robotics%20Embedded%20Internship&page_size=1",
            headers=identity_headers(EMAIL_B, OWNER_B),
        )
        if note_update.status_code != 200 or owner_b_view.status_code != 200 or owner_b_view.json()["items"][0].get("notes"):
            raise RuntimeError("Shared catalog notes were not isolated by user.")
        applied = client.post(f"{BASE_URL}/api/opportunities/-1/applied", headers=identity_headers(EMAIL_A, OWNER_A))
        apps_a = client.get(f"{BASE_URL}/api/applications", headers=identity_headers(EMAIL_A, OWNER_A))
        apps_b = client.get(f"{BASE_URL}/api/applications", headers=identity_headers(EMAIL_B, OWNER_B))
        if applied.status_code != 200 or apps_a.status_code != 200 or apps_b.status_code != 200 or len(apps_a.json()) != 1 or apps_b.json():
            raise RuntimeError("Shared opportunity application isolation failed.")
        results["notes_and_applications_isolation"] = "passed"
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(
                    client.get,
                    f"{BASE_URL}/api/opportunities/page?country=Mexico&page_size=12",
                    headers=identity_headers(email, owner),
                )
                for email, owner in ((EMAIL_A, OWNER_A), (EMAIL_B, OWNER_B))
            ]
            concurrent = [future.result() for future in futures]
        if any(response.status_code != 200 for response in concurrent):
            raise RuntimeError("Concurrent requests for different users failed.")
        results["concurrent_users"] = "passed"
        for path in ("/api/resume-studio/analysis?profile_id=general", "/api/best-resume/analysis"):
            response = client.get(f"{BASE_URL}{path}", headers=identity_headers(EMAIL_A, OWNER_A))
            if response.status_code != 200:
                raise RuntimeError(f"Synthetic user feature probe failed for {path.split('?')[0]} with {response.status_code}.")
        kospie = client.post(f"{BASE_URL}/api/kospie/analyze", headers=identity_headers(EMAIL_A, OWNER_A))
        if kospie.status_code != 200:
            raise RuntimeError(f"Synthetic KOSPIE analysis failed with {kospie.status_code}.")
        results["resume_studio_best_resume_kospie_applications"] = "passed"
        if size == 1412:
            studio = client.post(f"{BASE_URL}/api/resume-studio/resumes", headers=identity_headers(EMAIL_A, OWNER_A))
            studio_pdf_url = studio.json().get("pdf_url") if studio.status_code == 200 else None
            studio_pdf = client.get(f"{BASE_URL}{studio_pdf_url}", headers=identity_headers(EMAIL_A, OWNER_A)) if studio_pdf_url else None
            if not studio_pdf or studio_pdf.status_code != 200 or not studio_pdf.content.startswith(b"%PDF"):
                raise RuntimeError("Synthetic Resume Studio PDF generation/download failed.")

            best = client.post(f"{BASE_URL}/api/best-resume/versions", headers=identity_headers(EMAIL_A, OWNER_A))
            if best.status_code != 200:
                raise RuntimeError(f"Synthetic Best Resume generation failed with {best.status_code}.")
            deadline = time.monotonic() + 120
            best_version = best.json()
            while best_version.get("status") in {"queued", "generating"} and time.monotonic() < deadline:
                time.sleep(1)
                history = client.get(f"{BASE_URL}/api/best-resume/versions", headers=identity_headers(EMAIL_A, OWNER_A))
                if history.status_code != 200 or not history.json():
                    raise RuntimeError("Synthetic Best Resume generation history is unavailable.")
                best_version = history.json()[0]
            if best_version.get("status") != "compiled" or not best_version.get("pdf_url"):
                raise RuntimeError("Synthetic Best Resume did not finish PDF generation.")
            best_pdf = client.get(f"{BASE_URL}{best_version['pdf_url']}", headers=identity_headers(EMAIL_A, OWNER_A))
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
        owner, email = (OWNER_A, EMAIL_A) if cycle % 2 == 0 else (OWNER_B, EMAIL_B)
        with httpx.Client() as client:
            for path in ("/api/stats", f"/api/opportunities/page?country={country_paths[cycle % 3]}&page_size=24", "/api/jobs?page_size=10"):
                response, _ = request(client, path, identity_headers(email, owner))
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
    parser.add_argument("--report", default="memory-soak-results.json")
    args = parser.parse_args()
    report: dict = {
        "database": "isolated PostgreSQL service",
        "container_memory_limit_mib": 512,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "status": "running",
        "phase": "initialize",
        "scale": [],
    }
    exit_code = 0
    try:
        for size in (int(item) for item in args.sizes.split(",")):
            report["phase"] = f"seed:{size}"
            report["active_size"] = size
            expected = seed_database(size)
            report["phase"] = f"start_backend:{size}"
            start_backend(args.image)
            report["phase"] = f"scale:{size}"
            report["scale"].append(check_scale(size, expected, report))
            report.pop("active_size", None)
        report["phase"] = "soak"
        run_soak(args.soak_minutes, report)
        report["phase"] = "restart"
        run(["docker", "restart", BACKEND_NAME])
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{BASE_URL}/health", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(1)
        with httpx.Client() as client:
            restarted, elapsed = request(client, "/api/stats", identity_headers(EMAIL_A, OWNER_A))
        if restarted.status_code != 200 or restarted.json()["opportunity_catalog"]["total_unique"] != 10000:
            raise RuntimeError("Persistent PostgreSQL catalog did not survive full backend restart.")
        report["restart"] = {"status": "passed", "cold_summary_ms": round(elapsed * 1000, 1), "memory_mib": round(memory_mib(), 1)}
        logs = run(["docker", "logs", BACKEND_NAME], check=False)
        for scale in report["scale"]:
            for endpoint in scale["endpoints"].values():
                request_id = endpoint.get("request_id")
                if not request_id:
                    endpoint["sql_queries"] = None
                    continue
                matching = next((line for line in logs.splitlines() if f"request_id={request_id}" in line and "http_request" in line), "")
                match = re.search(r"sql_queries=(\d+)", matching)
                endpoint["sql_queries"] = int(match.group(1)) if match else None
        report["status"] = "passed"
        report["phase"] = "complete"
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = safe_error(exc)
        exit_code = 1
    finally:
        record_last_measurement(report)
        try:
            run(["docker", "rm", "-f", BACKEND_NAME], check=False)
            report["cleanup"] = {"container_removed": True}
        except Exception as exc:
            report["cleanup"] = {"container_removed": False, "error": safe_error(exc)}
            exit_code = 1
        report["completed_at"] = datetime.now(timezone.utc).isoformat()
        try:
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
