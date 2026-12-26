import logging

from app.services.memory_metrics import (
    begin_http_request,
    bind_request_id,
    end_http_request,
    measure_operation,
    memory_snapshot,
    record_sql_query,
    reset_request_id,
)


def test_request_metrics_track_concurrency_and_sql_without_query_text():
    request_id = "a" * 32
    token = bind_request_id(request_id)
    active = begin_http_request(request_id)
    try:
        record_sql_query()
        record_sql_query()
        remaining, queries = end_http_request(request_id)
    finally:
        reset_request_id(token)

    assert active >= 1
    assert remaining == active - 1
    assert queries == 2


def test_operation_log_contains_duration_records_and_memory(caplog):
    caplog.set_level(logging.INFO, logger="internship_radar.memory")
    with measure_operation("synthetic-test") as measurement:
        measurement.records_processed = 1412

    assert "operation=synthetic-test" in caplog.text
    assert "records=1412" in caplog.text
    assert "duration_ms=" in caplog.text
    assert "container_memory_limit_bytes" in caplog.text


def test_memory_snapshot_has_fixed_privacy_safe_fields():
    snapshot = memory_snapshot()
    assert set(snapshot) == {
        "rss_bytes", "peak_rss_bytes", "container_memory_bytes", "container_memory_limit_bytes",
        "container_memory_peak_bytes",
    }
    assert all(value is None or isinstance(value, int) for value in snapshot.values())
