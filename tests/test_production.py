"""Feature 15: production readiness — config, logging, readiness, limits, security, seed."""

import json
import logging
from datetime import date, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, select
from test_comparisons import HEADERS, A, B, comparison_app
from test_monitoring import client

from app.core.config import Settings
from app.core.logging import JsonFormatter, request_id_var
from app.core.security import TokenBuckets
from app.db.base import Base
from app.demo.seed import NOTE, SOURCE_NAME, build_csv, demo_price, seed_farmer, seed_prices
from app.main import create_app
from app.models import MarketPriceObservation, PriceImport, ProduceBatch, User

assert comparison_app and client

PROD = dict(
    _env_file=None,
    environment="production",
    database_url="postgresql+psycopg://u:p@db.example.com:5432/govinena",
    supabase_url="https://project.supabase.co",
    supabase_publishable_key="sb_publishable_example",
    cors_origins=["https://govinena.example.com"],
)


# ------------------------------------------------------------------ configuration


def test_valid_production_settings_disable_docs_and_enable_limits():
    settings = Settings(**PROD)
    assert settings.rate_limiting and not settings.api_docs


@pytest.mark.parametrize(
    "override, fragment",
    [
        ({"supabase_url": None}, "GOVINENA_SUPABASE_URL"),
        ({"supabase_url": "http://project.supabase.co"}, "must use https"),
        ({"cors_origins": ["http://localhost:3000"]}, "public https origins"),
        ({"reasoning_mode": "openai"}, "OPENAI_API_KEY"),
        ({"map_provider": "mapbox"}, "MAPBOX_ACCESS_TOKEN"),
        ({"log_level": "DEBUG"}, "DEBUG"),
        ({"database_url": "sqlite:///x.db"}, "PostgreSQL"),
    ],
)
def test_production_misconfiguration_fails_fast_without_leaking_values(override, fragment):
    with pytest.raises(ValidationError) as error:
        Settings(**{**PROD, **override})
    assert fragment in str(error.value)
    assert "sb_publishable_example" not in str(error.value)
    assert ":p@" not in str(error.value)


def test_production_app_hides_docs():
    application = create_app(Settings(**{**PROD, "database_url": PROD["database_url"]}))
    with TestClient(application) as test:
        assert test.get("/docs").status_code == 404
        assert test.get("/openapi.json").status_code == 404
    application.state.engine.dispose()


# ------------------------------------------------------------------ logging


def record(message, *args, **extra):
    item = logging.LogRecord("app.test", logging.INFO, __file__, 1, message, args, None)
    for key, value in extra.items():
        setattr(item, key, value)
    return json.loads(JsonFormatter().format(item))


@pytest.mark.parametrize(
    "secret",
    [
        "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abc",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature",
        "sk-proj-abcdefghijklmnop",
        "sb_publishable_abcdefghij",
        "postgresql://user:hunter2@db/x",
        "https://x.test/cb?access_token=abc123&ok=1",
        "farmer@example.com",
        "+94771234567",
        "0771234567",
    ],
)
def test_logs_redact_tokens_keys_credentials_and_contact_details(secret):
    output = record("failed for %s", secret)["message"]
    for fragment in ("hunter2", "abc123", "abcdefghij", "farmer@", "771234567", "eyJzdWIi"):
        assert fragment not in output
    assert "REDACTED" in output


def test_logs_keep_ordinary_numbers_and_allowlisted_ids():
    output = record("Accepted 1,250 kg at LKR 180.50", import_id="abc", password="x")
    assert output["message"] == "Accepted 1,250 kg at LKR 180.50"
    assert output["import_id"] == "abc" and "password" not in output


def test_correlation_id_propagates_from_request(client, caplog):
    caplog.set_level(logging.INFO)
    inbound = "frontend-req-12345678"
    response = client.get("/health", headers={"X-Request-ID": inbound})
    assert response.headers["x-request-id"] == inbound
    generated = client.get("/health", headers={"X-Request-ID": "bad id\nwith newline"})
    assert generated.headers["x-request-id"] != "bad id\nwith newline"
    assert len(generated.headers["x-request-id"]) == 32
    assert request_id_var.get() is None  # reset after the request
    assert any(getattr(r, "request_id", None) == inbound for r in caplog.records)


def test_request_logs_never_contain_body_or_authorization(client, capsys):
    from app.core.logging import configure_logging

    configure_logging("INFO")
    client.put(
        "/api/v1/farmer/profile/language",
        headers={"Authorization": "Bearer secret-token-value"},
        json={"preferred_language": "si", "contact_number": "0771234567"},
    )
    output = capsys.readouterr().err
    assert "secret-token-value" not in output and "0771234567" not in output


# ------------------------------------------------------------------ health / readiness


def test_health_is_public_and_ready_reports_migration_state(client):
    assert client.get("/health").json() == {"status": "ok"}
    response = client.get("/ready")
    # The test app uses create_all (no alembic_version) and no Supabase config.
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready" and response.headers["cache-control"] == "no-store"
    assert body["checks"]["database"] == "ok"
    assert body["checks"]["migrations"] == "pending"
    assert body["checks"]["monitoring_worker"] == "disabled"


def test_ready_when_migrated_and_configured(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config

    url = f"sqlite:///{tmp_path / 'ready.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config("alembic.ini")
    command.upgrade(config, "head")
    application = create_app(
        Settings(
            _env_file=None,
            environment="test",
            database_url=url,
            supabase_url="https://project.supabase.co",
            supabase_publishable_key="sb_publishable_example",
        )
    )
    with TestClient(application) as test:
        response = test.get("/ready")
    assert response.status_code == 200, response.text
    assert response.json()["checks"] == {
        "database": "ok",
        "migrations": "ok",
        "authentication": "configured",
        "monitoring_worker": "disabled",
    }
    assert "sb_publishable" not in response.text and "ready.db" not in response.text


def test_ready_reports_database_outage_without_details(client, monkeypatch):
    def broken():
        raise RuntimeError("connection to postgresql://user:pw@db failed")

    monkeypatch.setattr(client.app.state.engine, "connect", broken)
    response = client.get("/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["database"] == "unavailable"
    assert "pw@" not in response.text


# ------------------------------------------------------------------ security


def test_security_headers_and_cors(client):
    response = client.get("/health")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    allowed = client.options(
        "/api/v1/crops",
        headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "GET"},
    )
    assert allowed.headers["access-control-allow-origin"] == "http://localhost:3000"
    denied = client.options(
        "/api/v1/crops",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert "access-control-allow-origin" not in denied.headers


@pytest.mark.parametrize(
    "method, path",
    [
        ("get", "/api/v1/farmer/profile"),
        ("get", "/api/v1/produce"),
        ("get", "/api/v1/dashboard/summary"),
        ("get", "/api/v1/notifications"),
        ("get", "/api/v1/monitoring"),
        ("get", "/api/v1/decision-history"),
        ("put", "/api/v1/farmer/profile/language"),
        ("post", "/api/v1/agent/recommendations"),
        ("post", "/api/v1/prices/imports"),
    ],
)
def test_private_endpoints_require_authentication(client, method, path):
    response = getattr(client, method)(path)
    assert response.status_code == 401, (path, response.status_code)
    assert response.json()["error"]["code"] == "http_error"


def test_farmer_cannot_read_other_farmers_records(client, comparison_app):
    with comparison_app.state.session_factory() as session:
        batch = session.scalar(select(ProduceBatch.id).where(ProduceBatch.farmer_id == A))
    other = {"Authorization": "Bearer b"}
    assert client.get(f"/api/v1/produce/{batch}", headers=HEADERS).status_code == 200
    assert client.get(f"/api/v1/produce/{batch}", headers=other).status_code == 404
    assert B != A


def test_validation_errors_never_echo_input(client, comparison_app):
    secret = "<script>alert('x')</script>"
    response = client.post(
        "/api/v1/produce", headers=HEADERS, json={"crop_id": secret, "quantity_kg": "-1"}
    )
    assert response.status_code == 422
    assert secret not in response.text and "-1" not in response.text


def test_token_buckets_limit_and_refill():
    now = [0.0]
    buckets = TokenBuckets(2, max_keys=2, clock=lambda: now[0])
    assert buckets.take("a") == 0 and buckets.take("a") == 0
    assert buckets.take("a") > 0
    now[0] += 30  # one token per 30 s at 2/minute
    assert buckets.take("a") == 0
    buckets.take("b"), buckets.take("c")
    assert len(buckets.buckets) == 2  # bounded memory


def test_rate_limit_returns_429_with_retry_after():
    application = create_app(
        Settings(
            _env_file=None,
            environment="test",
            database_url="sqlite:///:memory:",
            rate_limit_enabled=True,
            rate_limit_per_minute=10,
        )
    )
    with TestClient(application) as test:
        statuses = [test.get("/api/v1/crops").status_code for _ in range(12)]
        limited = test.get("/api/v1/crops")
        assert test.get("/health").status_code == 200  # probes are exempt
    assert 429 in statuses and limited.status_code == 429
    assert int(limited.headers["retry-after"]) >= 1
    assert limited.json()["error"]["code"] == "rate_limited"


def test_expensive_endpoints_have_stricter_limit():
    application = create_app(
        Settings(
            _env_file=None,
            environment="test",
            database_url="sqlite:///:memory:",
            rate_limit_enabled=True,
            rate_limit_expensive_per_minute=2,
        )
    )
    with TestClient(application) as test:
        codes = [test.post("/api/v1/agent/recommendations").status_code for _ in range(3)]
    assert codes[:2] == [401, 401] and codes[2] == 429


# ------------------------------------------------------------------ worker recovery


async def test_worker_heartbeat_and_tick_failure_recovery(comparison_app, monkeypatch):
    import asyncio

    from app.services.monitoring_worker import MonitoringWorker

    worker = MonitoringWorker(comparison_app)
    calls = []

    async def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database restarting")
        return {}

    monkeypatch.setattr(worker, "run_once", flaky)
    monkeypatch.setattr(worker.settings, "monitoring_poll_seconds", 1)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run_forever(stop))
    await asyncio.sleep(1.3)
    stop.set()
    await asyncio.wait_for(task, 3)
    assert len(calls) >= 2  # survived the failed tick
    assert comparison_app.state.worker_heartbeat is not None


# ------------------------------------------------------------------ demo seed


def test_demo_prices_are_deterministic_and_labelled():
    today = date(2026, 12, 10)
    first = build_csv(["tomato"], ["m1", "m2"], today)
    assert first == build_csv(["tomato"], ["m1", "m2"], today)
    text = first.decode()
    assert text.count("SYNTHETIC") >= 28 and "SYNTHETIC" in NOTE and "SYNTHETIC" in SOURCE_NAME
    assert demo_price("tomato", "m1", today) == demo_price("tomato", "m1", today)
    assert len(text.strip().splitlines()) == 1 + 14 * 2


def test_seed_imports_through_validated_pipeline_and_is_repeatable(comparison_app):
    admin = uuid4()
    today = date(2026, 12, 10)
    with comparison_app.state.session_factory() as session:
        session.add(User(id=admin, email="admin@example.test"))
        session.commit()
        first = seed_prices(session, admin, today=today)
        assert first["accepted"] > 0 and first["rejected"] == 0
        count = session.scalar(select(func.count()).select_from(MarketPriceObservation))
        again = seed_prices(session, admin, today=today)
        assert again["replayed"] is True
        assert session.scalar(select(func.count()).select_from(MarketPriceObservation)) == count
        labels = set(
            session.scalars(
                select(MarketPriceObservation.source_name).where(
                    MarketPriceObservation.import_id == UUID(first["id"])
                )
            )
        )
        assert labels == {SOURCE_NAME}
        assert "SYNTHETIC" in session.get(PriceImport, UUID(first["id"])).verification_note


def test_seed_requires_existing_users(comparison_app):
    with comparison_app.state.session_factory() as session:
        with pytest.raises(ValueError, match="sign in once"):
            seed_prices(session, uuid4())
        with pytest.raises(ValueError, match="sign in once"):
            seed_farmer(session, uuid4())


def test_seed_farmer_is_idempotent(comparison_app):
    farmer = uuid4()
    with comparison_app.state.session_factory() as session:
        session.add(User(id=farmer, email="demo@example.test"))
        session.commit()
        first = seed_farmer(session, farmer)
        assert first["profile_created"] and first["batch_created"]
        assert seed_farmer(session, farmer) == {"profile_created": False, "batch_created": None}
        batch = session.scalar(select(ProduceBatch).where(ProduceBatch.farmer_id == farmer))
        assert "Synthetic" in batch.notes and batch.sell_by - batch.harvested_at > timedelta(0)


def test_empty_schema_creates_cleanly(tmp_path):
    from sqlalchemy import create_engine, inspect

    engine = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    Base.metadata.create_all(engine)
    assert "farmer_profiles" in inspect(engine).get_table_names()
    engine.dispose()
