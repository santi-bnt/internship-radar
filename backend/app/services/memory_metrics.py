"""Small, privacy-safe process and request metrics for constrained runtimes."""
from __future__ import annotations

import contextvars
import logging
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

logger = logging.getLogger("internship_radar.memory")
_request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
_lock = threading.Lock()
_active_requests = 0
_sql_counts: dict[str, int] = {}


@dataclass
class OperationMeasurement:
    records_processed: int = 0


def bind_request_id(value: str):
    return _request_id.set(value)


def reset_request_id(token) -> None:
    _request_id.reset(token)


def current_request_id() -> str:
    return _request_id.get()


def begin_http_request(request_id: str) -> int:
    global _active_requests
    with _lock:
        _active_requests += 1
        _sql_counts[request_id] = 0
        return _active_requests


def record_sql_query() -> None:
    request_id = current_request_id()
    if request_id == "-":
        return
    with _lock:
        if request_id in _sql_counts:
            _sql_counts[request_id] += 1


def end_http_request(request_id: str) -> tuple[int, int]:
    global _active_requests
    with _lock:
        queries = _sql_counts.pop(request_id, 0)
        _active_requests = max(0, _active_requests - 1)
        return _active_requests, queries


def _read_int(path: str) -> int | None:
    try:
        value = open(path, encoding="ascii").read().strip()
        return int(value) if value and value != "max" else None
    except (OSError, ValueError):
        return None


def memory_snapshot() -> dict[str, int | None]:
    """Read RSS/HWM and cgroup memory without psutil or platform dependencies."""
    rss_bytes = peak_rss_bytes = None
    try:
        with open("/proc/self/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("VmRSS:"):
                    rss_bytes = int(line.split()[1]) * 1024
                elif line.startswith("VmHWM:"):
                    peak_rss_bytes = int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass

    cgroup_current = _read_int("/sys/fs/cgroup/memory.current")
    cgroup_limit = _read_int("/sys/fs/cgroup/memory.max")
    cgroup_peak = _read_int("/sys/fs/cgroup/memory.peak")
    if cgroup_current is None:
        cgroup_current = _read_int("/sys/fs/cgroup/memory/memory.usage_in_bytes")
        cgroup_limit = _read_int("/sys/fs/cgroup/memory/memory.limit_in_bytes")
        cgroup_peak = _read_int("/sys/fs/cgroup/memory/memory.max_usage_in_bytes")
    return {
        "rss_bytes": rss_bytes,
        "peak_rss_bytes": peak_rss_bytes,
        "container_memory_bytes": cgroup_current,
        "container_memory_limit_bytes": cgroup_limit,
        "container_memory_peak_bytes": cgroup_peak,
    }


def log_startup_memory(code_version: str) -> None:
    logger.info("memory_startup request_id=- code_version=%s metrics=%s", code_version, memory_snapshot())


@contextmanager
def measure_operation(name: str) -> Iterator[OperationMeasurement]:
    before = memory_snapshot()
    started = time.perf_counter()
    measurement = OperationMeasurement()
    try:
        yield measurement
    finally:
        after = memory_snapshot()
        delta = {
            key: after[key] - before[key]
            if after.get(key) is not None and before.get(key) is not None
            else None
            for key in ("rss_bytes", "container_memory_bytes", "container_memory_peak_bytes")
        }
        logger.info(
            "memory_operation request_id=%s operation=%s duration_ms=%.1f records=%d before=%s after=%s delta=%s",
            current_request_id(), name, (time.perf_counter() - started) * 1000,
            measurement.records_processed, before, after, delta,
        )


def code_version() -> str:
    value = os.getenv("RENDER_GIT_COMMIT", "").strip()
    if not value:
        value = os.getenv("GIT_SHA", "").strip()
    return value[:40] if value else "unknown"
