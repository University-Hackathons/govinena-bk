"""Feature 10: continuous recommendation monitoring.

Reuses the real-service comparison fixture. Prices here are test-only observations.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_comparisons import BATCH, HEADERS, M1, M2, PAYLOAD, comparison_app, observation

from app.models import (
    AgentRun,
    MarketPriceObservation,
    MonitoredRecommendation,
    MonitoringEvent,
    MonitoringJob,
    ProduceBatch,
    RecommendationRevision,
)
from app.services.monitoring import enqueue_import, enqueue_price_changes
from app.services.monitoring_worker import MonitoringWorker

assert comparison_app
M3 = "nuwara-eliya-dec"


@pytest.fixture
def client(comparison_app):
    # Meegoda starts cheaper so Dambulla is the original recommendation.
    with comparison_app.state.session_factory() as session:
        row = session.scalar(
            select(MarketPriceObservation).where(MarketPriceObservation.market_id == M2)
        )
        row.price_per_kg = 150
        session.commit()
    with TestClient(comparison_app) as client:
        yield client


def accepted_run(client):
    result = client.post(
        "/api/v1/agent/recommendations", headers=HEADERS, json=PAYLOAD | {"market_ids": [M1, M2]}
    )
    assert result.status_code == 202, result.text
    run = client.get(f"/api/v1/agent/runs/{result.json()['id']}", headers=HEADERS).json()
    assert run["status"] == "completed" and run["recommendation"]["market_id"] == M1, run
    decided = client.post(
        f"/api/v1/agent/runs/{run['id']}/decision",
        headers=HEADERS,
        json={"revision": run["revision"], "action": "accept"},
    )
    assert decided.status_code == 200, decided.text
    return run["id"]


def start(client, **changes):
    result = client.post(
        "/api/v1/monitoring",
        headers=HEADERS,
        json={"agent_run_id": accepted_run(client)} | changes,
    )
    assert result.status_code == 201, result.text
    return result.json()


def detail(client, id, headers=HEADERS):
    result = client.get(f"/api/v1/monitoring/{id}", headers=headers)
    assert result.status_code == 200, result.text
    return result.json()


def tick(app):
    return asyncio.run(MonitoringWorker(app).run_once())


def count(app, model, *where):
    with app.state.session_factory() as session:
        return session.scalar(select(func.count()).select_from(model).where(*where))


def add_price(app, market=M2, price="260", hours=0.5, **changes):
    with app.state.session_factory() as session:
        row = observation(session, market, price, hours, **changes)
        session.commit()
        return row.id


def test_start_pause_resume_stop_and_no_evaluation_after_stop(client, comparison_app):
    monitor = start(client)
    assert monitor["status"] == "active" and monitor["data_status"] == "ok"
    assert monitor["current_recommendation"]["market_id"] == M1
    assert monitor["current_recommendation"]["source"] == "original_run"
    assert monitor["candidate_market_ids"] == [M1, M2]
    assert monitor["events"][0]["kind"] == "started"
    listed = client.get("/api/v1/monitoring?status=active", headers=HEADERS).json()
    assert [row["id"] for row in listed] == [monitor["id"]]
    id, version = monitor["id"], monitor["version"]
    # One live monitor per batch.
    duplicate = client.post(
        "/api/v1/monitoring", headers=HEADERS, json={"agent_run_id": monitor["original_run_id"]}
    )
    assert duplicate.status_code == 409
    paused = client.post(
        f"/api/v1/monitoring/{id}/pause", headers=HEADERS, json={"version": version}
    )
    assert paused.status_code == 200 and paused.json()["status"] == "paused"
    assert paused.json()["next_check_at"] is None
    stale = client.post(f"/api/v1/monitoring/{id}/resume", headers=HEADERS, json={"version": 0})
    assert stale.status_code == 409
    resumed = client.post(
        f"/api/v1/monitoring/{id}/resume",
        headers=HEADERS,
        json={"version": paused.json()["version"]},
    )
    assert resumed.status_code == 200 and resumed.json()["status"] == "active"
    stopped = client.post(
        f"/api/v1/monitoring/{id}/stop",
        headers=HEADERS,
        json={"version": resumed.json()["version"]},
    )
    assert stopped.status_code == 200 and stopped.json()["status"] == "cancelled"
    assert [event["kind"] for event in stopped.json()["events"]] == [
        "stopped",
        "resumed",
        "paused",
        "started",
    ]
    # A better price after stopping never causes another evaluation.
    add_price(comparison_app)
    with comparison_app.state.session_factory() as session:
        session.get(MonitoredRecommendation, UUID(id)).next_check_at = datetime.now(UTC)
        session.commit()
    runs = count(comparison_app, AgentRun)
    assert tick(comparison_app)["outcomes"] == []
    after = detail(client, id)
    assert after["last_checked_at"] is None and after["revisions"] == []
    assert count(comparison_app, AgentRun) == runs
    assert (
        client.post(f"/api/v1/monitoring/{id}/check", headers=HEADERS, json={}).status_code == 409
    )
    # The batch can be monitored again after the previous monitor ended.
    again = client.post(
        "/api/v1/monitoring", headers=HEADERS, json={"agent_run_id": monitor["original_run_id"]}
    )
    assert again.status_code == 201


def test_relevant_price_change_reinvokes_agent_and_creates_revision(client, comparison_app):
    monitor = start(client)
    runs = count(comparison_app, AgentRun)
    obs = add_price(comparison_app)
    with comparison_app.state.session_factory() as session:
        assert enqueue_price_changes(session, comparison_app.state.settings, [obs]) == 1
    result = tick(comparison_app)
    assert result["outcomes"] == ["revision_proposed"], result
    view = detail(client, monitor["id"])
    revision = view["pending_revision"]
    assert revision["previous"]["market_id"] == M1
    assert revision["proposed"]["market_id"] == M2
    # 100 kg, explicit no-loss, transport LKR 300 per market.
    assert revision["baseline_net_lkr"] == "19700.00"
    assert revision["proposed"]["expected_net_proceeds_lkr"] == "25700.00"
    assert revision["improvement_lkr"] == "6000.00"
    assert revision["reasoning_source"] == "agent" and revision["agent_run_id"]
    assert revision["trigger_reason"] == "price_change"
    assert count(comparison_app, AgentRun) == runs + 1
    assert view["events"][0]["kind"] == "revision_proposed"
    assert view["last_checked_at"] is not None
    accepted = client.post(
        f"/api/v1/monitoring/{monitor['id']}/revisions/{revision['id']}/decision",
        headers=HEADERS,
        json={"action": "accept"},
    )
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert body["current_recommendation"]["market_id"] == M2
    assert body["current_recommendation"]["source"] == "revision"
    assert body["pending_revision"] is None and body["revisions"][0]["status"] == "accepted"
    # Idempotent same decision; conflicting decision is rejected.
    path = f"/api/v1/monitoring/{monitor['id']}/revisions/{revision['id']}/decision"
    assert client.post(path, headers=HEADERS, json={"action": "accept"}).status_code == 200
    assert client.post(path, headers=HEADERS, json={"action": "reject"}).status_code == 409
    # Re-checking with no new data keeps the accepted recommendation and adds no revision.
    client.post(f"/api/v1/monitoring/{monitor['id']}/check", headers=HEADERS)
    assert count(comparison_app, RecommendationRevision) == 1


def test_irrelevant_changes_do_not_evaluate_or_call_llm(client, comparison_app, monkeypatch):
    from app.agents.market_reasoner import MarketReasoner

    monitor = start(client)
    calls = []
    original = MarketReasoner.plan

    async def counted(self, *args):
        calls.append(1)
        return await original(self, *args)

    monkeypatch.setattr(MarketReasoner, "plan", counted)
    runs = count(comparison_app, AgentRun)
    ids = [
        add_price(comparison_app, M2, "900", price_type="retail"),
        add_price(comparison_app, M3, "900"),
        add_price(comparison_app, M2, "900", crop_id="carrot"),
        add_price(comparison_app, M2, "900", quality="Grade A", quality_key="grade a"),
        # Older than the current Meegoda report: it cannot change the selected price.
        add_price(comparison_app, M2, "900", hours=5),
    ]
    with comparison_app.state.session_factory() as session:
        assert enqueue_price_changes(session, comparison_app.state.settings, ids) == 0
    result = tick(comparison_app)
    assert result["price_jobs"] == 0 and result["outcomes"] == []
    assert calls == [] and count(comparison_app, AgentRun) == runs
    assert count(comparison_app, MonitoringJob) == 0
    # A relevant but small change is evaluated deterministically without the agent.
    add_price(comparison_app, M2, "203")
    result = tick(comparison_app)
    assert result["outcomes"] == ["below_threshold"], result
    assert calls == [] and count(comparison_app, AgentRun) == runs
    view = detail(client, monitor["id"])
    assert view["revisions"] == [] and view["events"][0]["kind"] == "below_threshold"


def test_duplicate_events_create_one_job_and_one_revision(client, comparison_app):
    monitor = start(client)
    obs = add_price(comparison_app)
    with comparison_app.state.session_factory() as session:
        settings = comparison_app.state.settings
        assert enqueue_price_changes(session, settings, [obs]) == 1
        assert enqueue_price_changes(session, settings, [obs]) == 0
        import_id = session.get(MarketPriceObservation, obs).import_id
    assert enqueue_import(comparison_app.state.session_factory, settings, import_id) == 0
    assert count(comparison_app, MonitoringJob) == 1
    assert tick(comparison_app)["outcomes"] == ["revision_proposed"]
    assert tick(comparison_app)["outcomes"] == []
    # Same data via a manual check produces no repeated identical update.
    client.post(f"/api/v1/monitoring/{monitor['id']}/check", headers=HEADERS)
    assert count(comparison_app, RecommendationRevision) == 1
    with comparison_app.state.session_factory() as session:
        outcomes = session.scalars(select(MonitoringJob.outcome)).all()
    assert sorted(outcomes) == ["duplicate_revision", "revision_proposed"]
    # Rejecting keeps the original recommendation; the same proposal is not re-raised.
    revision = detail(client, monitor["id"])["revisions"][0]
    rejected = client.post(
        f"/api/v1/monitoring/{monitor['id']}/revisions/{revision['id']}/decision",
        headers=HEADERS,
        json={"action": "reject"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["current_recommendation"]["market_id"] == M1
    client.post(f"/api/v1/monitoring/{monitor['id']}/check", headers=HEADERS)
    assert count(comparison_app, RecommendationRevision) == 1


def test_deadline_expiration_and_finalized_sale_stop_monitoring(client, comparison_app):
    monitor = start(client)
    with comparison_app.state.session_factory() as session:
        row = session.get(MonitoredRecommendation, UUID(monitor["id"]))
        row.monitor_until = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    add_price(comparison_app)
    runs = count(comparison_app, AgentRun)
    result = tick(comparison_app)
    assert result["expired"] == 1 and result["outcomes"] == []
    view = detail(client, monitor["id"])
    assert view["status"] == "expired" and view["next_check_at"] is None
    assert view["events"][0]["kind"] == "expired" and view["revisions"] == []
    assert count(comparison_app, AgentRun) == runs
    resumed = client.post(
        f"/api/v1/monitoring/{monitor['id']}/resume",
        headers=HEADERS,
        json={"version": view["version"]},
    )
    assert resumed.status_code == 409
    # Restart on the same batch, then mark it sold: the pending job stops without evaluating.
    second = client.post(
        "/api/v1/monitoring", headers=HEADERS, json={"agent_run_id": monitor["original_run_id"]}
    )
    assert second.status_code == 201, second.text
    client.post(
        f"/api/v1/monitoring/{second.json()['id']}/pause", headers=HEADERS, json={"version": 0}
    )
    with comparison_app.state.session_factory() as session:
        session.get(ProduceBatch, BATCH).status = "sold"
        session.commit()
    tick(comparison_app)
    assert detail(client, second.json()["id"])["status"] == "completed"


def test_start_validation_and_ownership(client, comparison_app):
    run_id = accepted_run(client)
    bad = [
        {"agent_run_id": run_id, "check_interval_minutes": 1},
        {"agent_run_id": run_id, "min_improvement_pct": "101"},
        {"agent_run_id": run_id, "min_improvement_lkr": "-1"},
        {"agent_run_id": run_id, "unexpected": True},
        {"agent_run_id": "not-a-uuid"},
        {"agent_run_id": run_id, "monitor_until": "2026-01-01T00:00:00"},
    ]
    for payload in bad:
        assert client.post("/api/v1/monitoring", headers=HEADERS, json=payload).status_code == 422
    beyond = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    assert (
        client.post(
            "/api/v1/monitoring",
            headers=HEADERS,
            json={"agent_run_id": run_id, "monitor_until": beyond},
        ).status_code
        == 422
    )
    assert (
        client.post("/api/v1/monitoring", headers=HEADERS, json={"agent_run_id": str(uuid4())})
    ).status_code == 404
    # Another farmer cannot start, read or control the farmer's monitor.
    other = {"Authorization": "Bearer b"}
    assert (
        client.post("/api/v1/monitoring", headers=other, json={"agent_run_id": run_id}).status_code
        == 404
    )
    monitor = client.post("/api/v1/monitoring", headers=HEADERS, json={"agent_run_id": run_id})
    id = monitor.json()["id"]
    assert client.get(f"/api/v1/monitoring/{id}", headers=other).status_code == 404
    assert client.get("/api/v1/monitoring", headers=other).json() == []
    for action in ("pause", "resume", "stop"):
        assert (
            client.post(
                f"/api/v1/monitoring/{id}/{action}", headers=other, json={"version": 0}
            ).status_code
            == 404
        )
    assert client.post(f"/api/v1/monitoring/{id}/check", headers=other).status_code == 404
    assert client.get(f"/api/v1/monitoring/{id}").status_code == 401
    assert client.get("/api/v1/monitoring?status=selling", headers=HEADERS).status_code == 422


def test_rejected_run_cannot_be_monitored(client, comparison_app):
    result = client.post(
        "/api/v1/agent/recommendations", headers=HEADERS, json=PAYLOAD | {"market_ids": [M1]}
    )
    id = result.json()["id"]
    client.post(
        f"/api/v1/agent/runs/{id}/decision",
        headers=HEADERS,
        json={"revision": 0, "action": "reject"},
    )
    assert (
        client.post("/api/v1/monitoring", headers=HEADERS, json={"agent_run_id": id}).status_code
        == 409
    )


def test_worker_restart_reclaims_expired_lease_but_not_live_one(client, comparison_app):
    monitor = start(client)
    add_price(comparison_app)
    with comparison_app.state.session_factory() as session:
        assert enqueue_price_changes(session, comparison_app.state.settings) == 1
        job = session.scalar(select(MonitoringJob))
        # Simulate a worker that claimed the job and then crashed.
        job.status, job.attempts = "running", 1
        job.lease_token, job.lease_until = uuid4(), datetime.now(UTC) + timedelta(minutes=5)
        session.commit()
        job_id = job.id
    assert tick(comparison_app)["outcomes"] == []  # Live lease is respected.
    with comparison_app.state.session_factory() as session:
        session.get(MonitoringJob, job_id).lease_until = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    # A fresh worker (as after a restart) recovers the persisted job.
    assert tick(comparison_app)["outcomes"] == ["revision_proposed"]
    with comparison_app.state.session_factory() as session:
        job = session.get(MonitoringJob, job_id)
        assert job.status == "succeeded" and job.attempts == 2
    assert detail(client, monitor["id"])["pending_revision"]["proposed"]["market_id"] == M2


def test_outage_retries_then_fails_safely(client, comparison_app, monkeypatch):
    from app.services.monitoring import Evaluator

    monitor = start(client)

    async def offline(self, job_id):
        raise ConnectionError("database host secret must not leak")

    monkeypatch.setattr(Evaluator, "evaluate", offline)
    client.post(f"/api/v1/monitoring/{monitor['id']}/check", headers=HEADERS)
    for expected in ("retry_scheduled", "retry_scheduled", "failed"):
        with comparison_app.state.session_factory() as session:
            job = session.scalar(select(MonitoringJob))
            job.available_at = datetime.now(UTC) - timedelta(seconds=1)
            session.commit()
        outcomes = tick(comparison_app)["outcomes"]
        if outcomes:  # The request's background tick already consumed the first attempt.
            assert outcomes == [expected] or (expected, outcomes) == (
                "retry_scheduled",
                ["failed"],
            )
    with comparison_app.state.session_factory() as session:
        job = session.scalar(select(MonitoringJob))
        assert job.status == "failed" and job.attempts == 3
        assert job.last_error == "ConnectionError"
    view = detail(client, monitor["id"])
    assert view["status"] == "active" and view["consecutive_failures"] == 1
    assert view["events"][0]["kind"] == "check_failed"
    assert "secret" not in str(view)


def test_unavailable_data_and_periodic_fallback(client, comparison_app):
    monitor = start(client, check_interval_minutes=5)
    with comparison_app.state.session_factory() as session:
        for row in session.scalars(select(MarketPriceObservation)).all():
            row.observed_at = datetime.now(UTC) - timedelta(days=10)
        session.get(MonitoredRecommendation, UUID(monitor["id"])).next_check_at = datetime.now(
            UTC
        ) - timedelta(seconds=1)
        session.commit()
    result = tick(comparison_app)
    assert result["periodic_jobs"] == 1
    assert "data_unavailable" in result["outcomes"]
    view = detail(client, monitor["id"])
    assert view["data_status"] == "unavailable" and view["revisions"] == []
    assert view["current_recommendation"]["market_id"] == M1
    assert any(event["kind"] == "data_unavailable" for event in view["events"])
    assert view["last_checked_at"] is not None
    # Next periodic slot is scheduled, and fresh data restores the monitor.
    assert view["next_check_at"] > view["last_checked_at"]
    add_price(comparison_app, M1, "200")
    tick(comparison_app)
    restored = detail(client, monitor["id"])
    assert restored["data_status"] == "ok"
    assert count(comparison_app, MonitoringEvent, MonitoringEvent.kind == "data_restored") == 1


def test_current_market_becoming_ineligible_proposes_revision(client, comparison_app):
    monitor = start(client, min_improvement_lkr="100000")
    with comparison_app.state.session_factory() as session:
        row = session.scalar(
            select(MarketPriceObservation).where(MarketPriceObservation.market_id == M1)
        )
        row.observed_at = datetime.now(UTC) - timedelta(days=10)
        session.commit()
    client.post(f"/api/v1/monitoring/{monitor['id']}/check", headers=HEADERS)
    revision = detail(client, monitor["id"])["pending_revision"]
    # Threshold does not block replacing an invalid recommendation.
    assert revision["proposed"]["market_id"] == M2
    assert "no longer eligible" in revision["explanation"]
