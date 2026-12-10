"""JSON stdout 로그와 외부 호출 계측을 실제 DB 없이 검증합니다."""

from datetime import datetime
import json
from unittest.mock import Mock

import psycopg
import pytest
import requests
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import main, observability
from app.clients import recommendation
from app.services import feed


def log_records(capture):
    return [json.loads(line) for line in capture.readouterr().out.splitlines()]


@pytest.fixture
def logged_api(client, capsys):
    assert client.post("/v1/user/anonymous").status_code == 200
    capsys.readouterr()
    return feed, client, capsys


def test_health_db_events_keep_request_and_call_ids(logged_api, fake_db):
    _module, client, producer = logged_api
    fake_db.set(results=[{"ok": 1}])

    response = client.get("/health", headers={"X-Request-ID": "health-request"})

    assert response.status_code == 200
    records = log_records(producer)
    assert [record["event"] for record in records] == [
        "request.received", "request.validated", "db.request.started", "db.response.received",
        "db.request.started", "db.response.received", "db.request.started", "db.response.received",
        "response.ready", "response.completed",
    ]
    assert {record["request_id"] for record in records} == {"health-request"}
    assert response.headers["X-Request-ID"] == "health-request"
    started, received = records[4:6]
    assert started["call_id"] == received["call_id"]
    assert started["operation"] == received["operation"] == "health_check"
    assert (started["source"], started["destination"]) == ("was", "db")
    assert (received["source"], received["destination"]) == ("db", "was")
    assert received["started_at"] == started["event_at"]
    assert received["received_at"] == received["event_at"]
    assert datetime.fromisoformat(received["received_at"]).utcoffset().total_seconds() == 0
    assert received["duration_ms"] >= 0


def test_db_failure_preserves_503_without_logging_exception_text(logged_api, fake_db):
    _module, client, producer = logged_api
    fake_db.set(error=psycopg.OperationalError("private DSN and SQL text"))

    response = client.get("/health", headers={"X-Request-ID": "failed-query"})

    assert response.status_code == 503
    records = log_records(producer)
    assert [record["event"] for record in records] == [
        "request.received", "request.validated", "db.request.started", "db.response.received",
        "db.request.started", "db.call.failed", "db.request.started", "db.response.received",
        "response.ready", "response.completed",
    ]
    failure = records[5]
    assert failure["call_id"] == records[4]["call_id"]
    assert failure["error_type"] == "OperationalError"
    assert failure["event_at"] == failure["failed_at"]
    assert "received_at" not in failure
    assert "private DSN" not in json.dumps(records)


@pytest.mark.parametrize("sort_by,operation", [
    ("latest", "fetch_news"), ("popular", "fetch_ranked_news"),
])
def test_feed_shares_connection_between_read_and_write_calls(logged_api, fake_db, monkeypatch, sort_by, operation):
    module, client, producer = logged_api
    if sort_by == "popular":
        monkeypatch.setattr(module, "fetch_ranked_news", lambda *args, **kwargs: ([], False))
    else:
        fake_db.set(results=[[]])

    response = client.post("/v1/news/feed", json={"sort_by": sort_by})

    assert response.status_code == 200
    records = log_records(producer)
    external = [record for record in records if record["event"] in {
        "db.request.started", "db.response.received", "db.call.failed",
    }]
    assert [record["operation"] for record in external] == [
        "acquire_connection", "acquire_connection", operation, operation,
        "save_news_impressions", "save_news_impressions", "commit_and_release", "commit_and_release",
    ]
    if sort_by == "latest":
        query = next(record for record in records if record["event"] == "db.query.completed")
        assert query["operation"] == "fetch_news"
        assert query["execute_ms"] >= 0
        assert query["fetch_ms"] >= 0
        assert query["duration_ms"] == pytest.approx(query["execute_ms"] + query["fetch_ms"])
        assert query["row_count"] == 0
    assert external[0]["call_id"] == external[1]["call_id"]
    assert external[2]["call_id"] == external[3]["call_id"]
    assert external[0]["call_id"] != external[2]["call_id"]
    assert external[4]["call_id"] == external[5]["call_id"]


def test_recommendation_and_its_db_calls_use_http_request_log_id(logged_api, monkeypatch):
    _module, client, producer = logged_api
    http = requests.Response()
    http.status_code = 200
    http._content = json.dumps({
        "model_version": "test-model", "next_cursor": None,
        "items": [{"article_id": "a", "score": 0.8, "position": 1}],
    }).encode()
    post = Mock(return_value=http)
    monkeypatch.setattr(recommendation.requests, "post", post)
    article = {
        "article_id": "a", "title": "제목", "subtitle": None, "summary": None,
        "tags": [], "category": "경제", "subcategory": None,
        "published_at": datetime.fromisoformat("2026-12-02T00:00:00+00:00"),
        "author": None, "publisher": None, "language": "ko", "is_synthetic": True,
        "url": None, "image_url": None, "image_caption": None, "is_liked": False,
    }
    monkeypatch.setattr(feed, "fetch_news_by_ids", lambda *args: [article])
    monkeypatch.setattr(feed, "save_news_impressions", Mock())
    response = client.post(
        "/v1/news/feed", json={"sort_by": "recommended"},
        headers={"X-Request-ID": "outer-request"},
    )

    assert response.status_code == 200
    assert response.json()["items"][0]["article_id"] == "a"
    records = [record for record in log_records(producer) if record["event"].startswith(("db.", "inference."))]
    assert [(record["event"], record["operation"]) for record in records] == [
        ("inference.request.started", "request_recommendations"),
        ("inference.response.received", "request_recommendations"),
        ("db.request.started", "acquire_connection"),
        ("db.response.received", "acquire_connection"),
        ("db.request.started", "fetch_news_by_ids"),
        ("db.response.received", "fetch_news_by_ids"),
        ("db.request.started", "save_news_impressions"),
        ("db.response.received", "save_news_impressions"),
        ("db.request.started", "commit_and_release"),
        ("db.response.received", "commit_and_release"),
    ]
    assert {record["request_id"] for record in records} == {"outer-request"}
    assert records[1]["status_code"] == 200
    assert len({record["call_id"] for record in records}) == 5
    assert "traceparent" in post.call_args.kwargs["headers"]
    assert post.call_args.kwargs["headers"]["X-Request-ID"] == "outer-request"
    feed_request_id = response.json()["request_id"]
    assert post.call_args.kwargs["json"]["request_id"] == feed_request_id
    assert feed_request_id != "outer-request"
    assert {record["feed_request_id"] for record in records} == {feed_request_id}


@pytest.mark.parametrize("status", [200, 503])
def test_recommended_api_records_received_http_status(logged_api, monkeypatch, status):
    _module, client, producer = logged_api
    http = requests.Response()
    http.status_code = status
    http._content = json.dumps({
        "model_version": "test-model", "items": [], "next_cursor": None,
    }).encode()
    monkeypatch.setattr(recommendation.requests, "post", Mock(return_value=http))

    response = client.post(
        "/v1/news/feed", json={"sort_by": "recommended"},
        headers={"X-Request-ID": "recommend-request"},
    )

    assert response.status_code == status
    records = log_records(producer)
    received = next(record for record in records if record["event"] == "inference.response.received")
    assert received["status_code"] == status
    assert {record["request_id"] for record in records} == {"recommend-request"}
    assert not any(record["event"].startswith("db.") for record in records)


def test_recommendation_timeout_has_failure_without_response_event(logged_api, monkeypatch):
    _module, client, producer = logged_api
    post = Mock(side_effect=requests.Timeout("private URL"))
    monkeypatch.setattr(recommendation.requests, "post", post)

    response = client.post("/v1/news/feed", json={"sort_by": "recommended"})

    assert response.status_code == 503
    records = log_records(producer)
    failure = next(record for record in records if record["event"] == "inference.call.failed")
    assert failure["error_type"] == "Timeout"
    assert failure["request_id"] == post.call_args.kwargs["headers"]["X-Request-ID"]
    assert failure["feed_request_id"] == post.call_args.kwargs["json"]["request_id"]
    assert records[-1]["feed_request_id"] == failure["feed_request_id"]
    assert "received_at" not in failure
    assert not any(record["event"] == "inference.response.received" for record in records)
    assert "private URL" not in json.dumps(records)


def test_stdout_is_json_with_event_ids_input_output_and_trace(logged_api, fake_db):
    _module, client, capture = logged_api
    fake_db.set(results=[[]])
    response = client.post("/v1/news/feed", json={"category": "경제\n증권", "sort_by": "latest"})
    assert response.status_code == 200
    records = log_records(capture)
    assert len({record["event_id"] for record in records}) == len(records)
    assert {record["schema_version"] for record in records} == {1}
    assert {record["trace_id"] for record in records} == {response.headers["X-Trace-ID"]}
    completed = records[-1]
    assert completed["event"] == "response.completed"
    assert completed["input"]["category"] == "경제\n증권"
    assert completed["feed_request_id"] == response.json()["request_id"]
    assert completed["output"] == {
        "item_count": 0, "has_next_cursor": False,
    }
    assert completed["response_bytes"] == len(response.content)
    assert "news_reader" not in json.dumps(records)
    assert "was_ready;dur=" in response.headers["Server-Timing"]


@pytest.mark.parametrize("status,body", [(401, {}), (422, {"sort_by": "unknown"})])
def test_auth_and_validation_failures_still_have_terminal_logs(logged_api, status, body):
    _module, client, capture = logged_api
    if status == 401:
        client.cookies.clear()
    response = client.post("/v1/news/feed", json=body)
    assert response.status_code == status
    records = log_records(capture)
    assert [r["event"] for r in records] == ["request.received", "response.ready", "response.completed"]
    assert records[-1]["status_code"] == status
    assert "input" not in records[-1]


def test_connection_failure_is_measured_separately(logged_api, fake_db):
    _module, client, capture = logged_api
    fake_db.fail_connect("private connection details")
    assert client.get("/health").status_code == 503
    records = log_records(capture)
    failure = next(r for r in records if r["event"] == "db.call.failed")
    assert failure["operation"] == "acquire_connection"
    assert not any(r.get("operation") == "health_check" for r in records)
    assert "private connection" not in json.dumps(records)


def test_commit_failure_does_not_appear_as_success(logged_api, fake_db, monkeypatch):
    _module, client, capture = logged_api
    connection = fake_db.set(results=[{"ok": 1}])

    def fail_commit(self, *_exc):
        raise psycopg.OperationalError("private commit detail")

    monkeypatch.setattr(type(connection), "__exit__", fail_commit)
    assert client.get("/health").status_code == 503
    failure = next(r for r in log_records(capture) if r["event"] == "db.call.failed")
    assert failure["operation"] == "commit_and_release"


def test_untrusted_proxy_timing_is_ignored(logged_api, fake_db):
    _module, client, capture = logged_api
    fake_db.set(results=[{"ok": 1}])
    client.get("/health", headers={"X-Request-Forwarder": "nginx", "X-Nginx-Forwarded-At": "1796000000.123"})
    assert "nginx_forwarded_at_unix" not in log_records(capture)[0]


def test_proxy_timing_and_malformed_headers(logged_api, fake_db, monkeypatch):
    _module, client, capture = logged_api
    monkeypatch.setenv("TRUST_PROXY_TIMING_HEADERS", "true")
    fake_db.set(results=[{"ok": 1}])
    response = client.get("/health", headers={
        "X-Request-ID": "x" * 129, "X-Request-Forwarder": "nginx",
        "X-Nginx-Location-Entered-At": "1796000000.001", "X-Nginx-Forwarded-At": "nan",
    })
    from uuid import UUID

    UUID(response.headers["X-Request-ID"])
    record = log_records(capture)[0]
    assert record["nginx_location_entered_at_unix"] == 1796000000.001
    assert "nginx_forwarded_at_unix" not in record


def test_gateway_preserves_nginx_timing_with_its_own_hop(logged_api, fake_db, monkeypatch):
    _module, client, capture = logged_api
    monkeypatch.setenv("TRUST_PROXY_TIMING_HEADERS", "true")
    fake_db.set(results=[{"ok": 1}])
    assert client.get("/health", headers={
        "X-Request-Forwarder": "frontend_proxy", "X-Nginx-Forwarded-At": "1796000000.123",
        "X-Gateway-Received-At": "1796000000.124", "X-Gateway-Forwarded-At": "1796000000.125",
    }).status_code == 200
    record = log_records(capture)[0]
    assert record["nginx_forwarded_at_unix"] == 1796000000.123
    assert record["gateway_received_at_unix"] == 1796000000.124
    assert record["gateway_forwarded_at_unix"] == 1796000000.125
    assert record["nginx_forward_to_was_observed_ms"] >= record["gateway_forward_to_was_observed_ms"]


def test_w3c_parent_propagates_to_server_and_child_spans(logged_api, fake_db, monkeypatch):
    _module, client, capture = logged_api
    observability.shutdown_tracing()
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(observability, "_provider", provider)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-project")
    trace_id = "1234567890abcdef1234567890abcdef"
    parent_id = "1234567890abcdef"
    fake_db.set(results=[{"ok": 1}])
    response = client.get("/health", headers={"traceparent": f"00-{trace_id}-{parent_id}-01"})
    assert response.headers["X-Trace-ID"] == trace_id
    records = log_records(capture)
    assert {r["logging.googleapis.com/trace"] for r in records} == {f"projects/example-project/traces/{trace_id}"}
    spans = exporter.get_finished_spans()
    server = next(s for s in spans if s.name == "GET /health")
    assert server.parent.span_id == int(parent_id, 16)
    assert {s.parent.span_id for s in spans if s is not server} == {server.context.span_id}
    assert {s.name for s in spans} == {
        "GET /health", "db.acquire_connection", "db.health_check", "db.commit_and_release",
    }


def test_streaming_response_is_not_buffered_and_completion_is_separate(capsys):
    app = FastAPI()
    app.add_middleware(observability.RequestObservabilityMiddleware)

    @app.get("/stream")
    def stream():
        async def chunks():
            yield b"first"
            yield b"second"
        return StreamingResponse(chunks())

    response = TestClient(app).get("/stream")
    assert response.content == b"firstsecond"
    records = log_records(capsys)
    assert [r["event"] for r in records] == ["request.received", "response.ready", "response.completed"]
    assert records[-1]["response_bytes"] == 11
    assert records[-1]["duration_ms"] >= records[-2]["duration_ms"]
    assert "firstsecond" not in json.dumps(records)


def test_unhandled_failure_has_safe_failure_record(capsys):
    app = FastAPI()
    app.add_middleware(observability.RequestObservabilityMiddleware)

    @app.get("/fail")
    def fail():
        raise RuntimeError("secret exception text")

    assert TestClient(app, raise_server_exceptions=False).get("/fail").status_code == 500
    records = log_records(capsys)
    assert records[-1]["event"] == "request.failed"
    assert records[-1]["error_type"] == "RuntimeError"
    assert records[-1]["response_complete"] is False
    assert "secret exception" not in json.dumps(records)


def test_stdout_failure_preserves_api_result(logged_api, fake_db, monkeypatch):
    _module, client, _capture = logged_api
    fake_db.set(results=[{"ok": 1}])
    monkeypatch.setattr(observability.sys.stdout, "write", Mock(side_effect=OSError("full")))
    assert client.get("/health").status_code == 200


def test_concurrent_requests_keep_separate_input_output_and_trace(capsys):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from fastapi import Request

    app = FastAPI()
    app.add_middleware(observability.RequestObservabilityMiddleware)

    @app.get("/parallel/{index}")
    async def parallel(index: int, request: Request):
        observability.send_log("request.validated", request.state.request_id, input={"index": index})
        await asyncio.sleep(0.01)
        return observability.with_output_summary({"items": list(range(index))})

    client = TestClient(app)
    with ThreadPoolExecutor(max_workers=4) as executor:
        responses = list(executor.map(lambda i: client.get(f"/parallel/{i}", headers={"X-Request-ID": f"parallel-{i}"}), range(4)))
    records = log_records(capsys)
    assert {r.status_code for r in responses} == {200}
    for index, response in enumerate(responses):
        group = [r for r in records if r["request_id"] == f"parallel-{index}"]
        assert {r["trace_id"] for r in group} == {response.headers["X-Trace-ID"]}
        assert group[-1]["input"] == {"index": index}
        assert group[-1]["output"]["item_count"] == index


def test_latest_feed_terminal_timing_sums_db_calls(logged_api, monkeypatch):
    import time

    module, client, capture = logged_api

    def fetch(*_args, **_kwargs):
        time.sleep(0.003)
        return [], False

    monkeypatch.setattr(module, "fetch_news", fetch)
    assert client.post("/v1/news/feed", json={"sort_by": "latest"}).status_code == 200
    records = log_records(capture)
    completed = records[-1]
    timing = completed["timing"]
    db_calls = [r for r in records if r["event"] == "db.response.received"]
    assert timing["db_calls"] == len(db_calls) == 4
    assert timing["db_ms"] == round(sum(r["duration_ms"] for r in db_calls), 1)
    assert timing["db_ms"] > 0
    assert timing["total_ms"] == round(completed["duration_ms"], 1)
    assert timing["total_ms"] >= timing["db_ms"]
    assert timing["inference_calls"] == timing["inference_ms"] == 0
    assert timing["failed_calls"] == 0


def test_recommended_feed_terminal_timing_matches_inference(logged_api, monkeypatch):
    import time

    _module, client, capture = logged_api

    def recommend(*_args, **_kwargs):
        time.sleep(0.003)
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"model_version":"test-model","items":[],"next_cursor":null}'
        return response

    monkeypatch.setattr(recommendation.requests, "post", recommend)
    assert client.post("/v1/news/feed", json={"sort_by": "recommended"}).status_code == 200
    records = log_records(capture)
    received = next(r for r in records if r["event"] == "inference.response.received")
    timing = records[-1]["timing"]
    assert timing["inference_calls"] == 1
    assert timing["inference_ms"] == round(received["duration_ms"], 1)
    assert timing["inference_ms"] > 0
    assert timing["db_calls"] == timing["db_ms"] == timing["db_pool_wait_ms"] == 0


def test_timeout_is_counted_in_terminal_timing(logged_api, monkeypatch):
    _module, client, capture = logged_api
    monkeypatch.setattr(recommendation.requests, "post", Mock(side_effect=requests.Timeout("private URL")))
    assert client.post("/v1/news/feed", json={"sort_by": "recommended"}).status_code == 503
    records = log_records(capture)
    failure = next(r for r in records if r["event"] == "inference.call.failed")
    timing = records[-1]["timing"]
    assert timing["failed_calls"] == timing["inference_calls"] == 1
    assert timing["inference_ms"] == round(failure["duration_ms"], 1)
    assert "private URL" not in json.dumps(records)


def test_pool_wait_timing_matches_all_connection_acquisitions(logged_api, monkeypatch):
    import time

    module, client, capture = logged_api
    original_connect = module.connect

    def waiting_connect():
        time.sleep(0.003)
        return original_connect()

    monkeypatch.setattr(module, "connect", waiting_connect)
    assert client.post("/v1/news/feed", json={}).status_code == 200
    records = log_records(capture)
    acquired = [r for r in records if r["event"] == "db.response.received" and r["operation"] == "acquire_connection"]
    assert len(acquired) == 1
    timing = records[-1]["timing"]
    assert timing["db_pool_wait_ms"] == round(sum(r["duration_ms"] for r in acquired), 1)
    assert timing["db_ms"] >= timing["db_pool_wait_ms"] > 0


def test_no_external_calls_still_have_complete_zero_call_fields(logged_api):
    _module, client, capture = logged_api
    client.cookies.clear()
    assert client.post("/v1/news/feed", json={}).status_code == 401
    completed = log_records(capture)[-1]
    timing = completed["timing"]
    assert set(timing) == {
        "total_ms", "db_ms", "db_calls", "db_pool_wait_ms", "inference_ms", "inference_calls", "other_ms", "failed_calls",
    }
    for field in ("db_ms", "db_calls", "db_pool_wait_ms", "inference_ms", "inference_calls", "failed_calls"):
        assert timing[field] == 0
    assert timing["total_ms"] == timing["other_ms"] == round(completed["duration_ms"], 1)


def test_request_failure_also_has_timing_and_instance(capsys):
    from fastapi import Request

    app = FastAPI()
    app.add_middleware(observability.RequestObservabilityMiddleware)

    @app.get("/fail-after-db")
    def fail(request: Request):
        with observability.log_external_call(request.state.request_id, "db", "failing_query"):
            raise RuntimeError("private error detail")

    assert TestClient(app, raise_server_exceptions=False).get("/fail-after-db").status_code == 500
    records = log_records(capsys)
    failure = records[-1]
    assert failure["event"] == "request.failed"
    assert failure["timing"]["failed_calls"] == failure["timing"]["db_calls"] == 1
    assert failure["timing"]["total_ms"] == round(failure["duration_ms"], 1)
    assert set(failure["instance"]) == {"revision", "started_at", "uptime_s", "request_seq", "cold_start"}
    assert "private error detail" not in json.dumps(records)


def test_concurrent_sync_endpoints_keep_separate_timing(capsys):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from fastapi import Request

    app = FastAPI()
    app.add_middleware(observability.RequestObservabilityMiddleware)

    @app.get("/timing/{calls}")
    def measured(calls: int, request: Request):
        for _ in range(calls):
            with observability.log_external_call(request.state.request_id, "db", "threaded_query"):
                time.sleep(0.002)
        return {"ok": True}

    client = TestClient(app)
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda calls: client.get(f"/timing/{calls}", headers={"X-Request-ID": f"timing-{calls}"}), (1, 3)))
    assert {response.status_code for response in responses} == {200}
    records = log_records(capsys)
    for calls in (1, 3):
        group = [r for r in records if r["request_id"] == f"timing-{calls}"]
        received = [r for r in group if r["event"] == "db.response.received"]
        assert group[-1]["timing"]["db_calls"] == len(received) == calls
        assert group[-1]["timing"]["db_ms"] == round(sum(r["duration_ms"] for r in received), 1)


def test_unknown_destinations_are_accumulated_and_overlaps_have_null_other():
    from threading import Lock

    state = {
        "timing_lock": Lock(),
        "timing": {"db": {"ms": 0.0, "calls": 0}, "inference": {"ms": 0.0, "calls": 0},
                   "db_pool_wait_ms": 0.0, "failed_calls": 0},
    }
    token = observability._request_context.set(state)
    try:
        observability._accumulate_timing("cache", "lookup", 1.23, False)
        observability._accumulate_timing("db", "parallel_query", 20.04, False)
        observability._accumulate_timing("inference", "parallel_request", 20.04, False)
        summary = observability._timing_summary(state, 30.06)
    finally:
        observability._request_context.reset(token)
    assert summary["cache_calls"] == 1
    assert summary["cache_ms"] == 1.2
    assert summary["other_ms"] is None
    assert summary["total_ms"] == 30.1


def test_instance_first_request_flag_and_sequence(logged_api, monkeypatch):
    _module, client, capture = logged_api
    monkeypatch.setattr(observability, "_request_sequence", 0)
    monkeypatch.setenv("K_REVISION", "test-revision")
    for _ in range(2):
        assert client.post("/v1/news/feed", json={}).status_code == 200
    records = [r for r in log_records(capture) if r["event"] == "response.completed"]
    first, second = [r["instance"] for r in records]
    assert first["request_seq"] == 1 and second["request_seq"] == 2
    assert first["cold_start"] is True and second["cold_start"] is False
    assert first["started_at"] == second["started_at"] == observability._instance_started_at
    assert datetime.fromisoformat(first["started_at"]).utcoffset().total_seconds() == 0
    assert first["revision"] == second["revision"] == "test-revision"
    assert second["uptime_s"] >= first["uptime_s"] >= 0


@pytest.mark.parametrize("primary,expected", [("primary-project", "primary-project"), ("", "fallback-project")])
def test_project_id_environment_is_cached_at_configuration(logged_api, monkeypatch, primary, expected):
    _module, client, capture = logged_api
    observability.shutdown_tracing()
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", primary)
    monkeypatch.setenv("GCP_PROJECT", "fallback-project")
    monkeypatch.setenv("K_SERVICE", "news-feed")
    urlopen = Mock(side_effect=AssertionError("metadata must not be used"))
    monkeypatch.setattr(observability.urllib.request, "urlopen", urlopen)
    observability.configure_tracing()
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "changed-after-startup")
    client.cookies.clear()
    assert client.post("/v1/news/feed", json={}).status_code == 401
    records = log_records(capture)
    assert all(r["logging.googleapis.com/trace"].startswith(f"projects/{expected}/traces/") for r in records)
    urlopen.assert_not_called()


def test_project_id_metadata_is_read_once_before_requests(logged_api, monkeypatch):
    from io import BytesIO

    _module, client, capture = logged_api
    observability.shutdown_tracing()
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GCP_PROJECT", raising=False)
    monkeypatch.setenv("K_SERVICE", "news-feed")

    def metadata(request, *, timeout):
        assert observability._request_context.get() is None
        assert request.full_url == "http://metadata.google.internal/computeMetadata/v1/project/project-id"
        assert request.get_header("Metadata-flavor") == "Google"
        assert timeout == 0.5
        return BytesIO(b"metadata-project\n")

    urlopen = Mock(side_effect=metadata)
    monkeypatch.setattr(observability.urllib.request, "urlopen", urlopen)
    observability.configure_tracing()
    observability.configure_tracing()
    client.cookies.clear()
    for _ in range(2):
        assert client.post("/v1/news/feed", json={}).status_code == 401
    records = log_records(capture)
    assert all(r["logging.googleapis.com/trace"].startswith("projects/metadata-project/traces/") for r in records)
    urlopen.assert_called_once()


def test_metadata_failure_is_cached_and_does_not_fail_requests(logged_api, monkeypatch):
    from urllib.error import URLError

    _module, client, capture = logged_api
    observability.shutdown_tracing()
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GCP_PROJECT", raising=False)
    monkeypatch.setenv("K_SERVICE", "news-feed")
    urlopen = Mock(side_effect=URLError("private network detail"))
    monkeypatch.setattr(observability.urllib.request, "urlopen", urlopen)
    observability.configure_tracing()
    observability.configure_tracing()
    for _ in range(2):
        assert client.post("/v1/news/feed", json={}).status_code == 200
    records = log_records(capture)
    assert all("logging.googleapis.com/trace" not in r for r in records)
    assert "private network detail" not in json.dumps(records)
    urlopen.assert_called_once()


def test_all_stdout_event_times_match_observed_times(logged_api):
    _module, client, capture = logged_api
    assert client.post("/v1/news/feed", json={}).status_code == 200
    assert all(r["time"] == r["event_at"] for r in log_records(capture))


@pytest.mark.parametrize("failure", [False, True])
def test_call_start_events_can_be_disabled_without_losing_timing(logged_api, fake_db, monkeypatch, failure):
    _module, client, capture = logged_api
    monkeypatch.setenv("LOG_CALL_START_EVENTS", "false")
    fake_db.set(results=[{"ok": 1}], error=psycopg.OperationalError("private SQL") if failure else None)
    assert client.get("/health").status_code == (503 if failure else 200)
    records = log_records(capture)
    assert not any(r["event"].endswith(".request.started") for r in records)
    assert records[-1]["timing"]["db_calls"] == 3
    assert records[-1]["timing"]["failed_calls"] == int(failure)
    for record in records:
        if record["event"].startswith("db."):
            assert "started_at" in record and "duration_ms" in record
