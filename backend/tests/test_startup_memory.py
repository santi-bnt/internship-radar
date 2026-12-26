import os
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app


def test_health_request_has_correlation_id_and_never_logs_query_string(caplog):
    marker = "private-query-marker-should-not-appear"
    with TestClient(app) as client:
        response = client.get(f"/health?marker={marker}")

    assert response.status_code == 200
    assert len(response.headers["x-request-id"]) == 32
    assert response.headers.get("x-code-version")
    assert marker not in caplog.text


def test_disabled_render_search_scheduler_does_not_import_heavy_optional_work():
    backend = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env.update({"SCHEDULER_ENABLED": "false", "SEARCH_SCHEDULER_ENABLED": "false"})
    script = """
import sys
from app.main import app
from app.jobs.scheduler import start_scheduler
start_scheduler()
for module in ('apscheduler', 'openai', 'pypdf', 'app.jobs.refresh'):
    assert module not in sys.modules, module
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=backend,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
