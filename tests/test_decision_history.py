"""Feature 12: recommendation history, farmer decisions and reported sale outcomes."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from test_comparisons import BATCH, HEADERS, M1, M2, NOW, PAYLOAD, comparison_app
from test_monitoring import accepted_run, add_price, client, tick

from app.models import AgentRun, DecisionRecord
from app.models.decision import ImmutableSnapshotError
from app.schemas.prices import SL

assert comparison_app and client
OTHER = {"Authorization": "Bearer b"}
BASE = "/api/v1/decision-history"


def page(client, headers=HEADERS, **params):
    result = client.get(BASE, headers=headers, params=params)
    assert result.status_code == 200, result.text
    return result.json()


def record_for(client, run_id):
    return next(row for row in page(client)["items"] if row["agent_run_id"] == run_id)


def detail(client, id, headers=HEADERS):
    result = client.get(f"{BASE}/{id}", headers=headers)
    assert result.status_code == 200, result.text
    return result.json()


def pending_run(client, **changes):
    result = client.post(
        "/api/v1/agent/recommendations",
        headers=HEADERS,
        json=PAYLOAD | {"market_ids": [M1, M2]} | changes,
    )
    assert result.status_code == 202, result.text
    return result.json()["id"]


def outcome(client, id, headers=HEADERS, **values):
    return client.put(f"{BASE}/{id}/outcome", headers=headers, json=values)


SOLD = (NOW - timedelta(hours=1)).isoformat()


def test_snapshot_captured_and_immutable_through_decisions_and_outcomes(client, comparison_app):
    run_id = pending_run(client)
    with comparison_app.state.session_factory() as session:
        captured = session.scalar(
            select(DecisionRecord).where(DecisionRecord.agent_run_id == UUID(run_id))
        )
        assert captured is not None and captured.decision == "pending"
    record = record_for(client, run_id)
    original = detail(client, record["id"])
    assert original["snapshot_verified"] is True
    assert original["estimate"]["kind"] == "estimate"
    assert original["estimate"]["market_id"] == M1
    assert original["estimate"]["expected_net_proceeds_lkr"] == "19700.00"
    snap = original["snapshot"]
    assert snap["recommended"]["transport_cost_lkr"] == "300.00"
    assert snap["recommended"]["price_per_kg"] is not None
    assert snap["constraints"]["assume_no_loss"] is True
    assert [row["market_id"] for row in snap["alternatives"]] == [M2]
    assert snap["batch"]["quantity_kg"]
    assert original["outcome"]["status"] == "not_recorded"
    # Accept through the existing recommendation flow; history mirrors it.
    client.post(
        f"/api/v1/agent/runs/{run_id}/decision",
        headers=HEADERS,
        json={"revision": 0, "action": "accept"},
    )
    assert (
        outcome(client, record["id"], quantity_sold_kg="50", price_per_kg="210").status_code == 200
    )
    # Later data changes never alter the recorded estimate.
    add_price(comparison_app, M1, "999")
    after = detail(client, record["id"])
    assert after["decision"] == "accepted"
    assert after["snapshot"] == snap and after["snapshot_verified"] is True
    assert after["estimate"] == original["estimate"]
    assert [event["kind"] for event in after["events"]] == [
        "recommendation_recorded",
        "decision_accepted",
        "outcome_recorded",
    ]
    # The ORM refuses to rewrite snapshot fields.
    with comparison_app.state.session_factory() as session:
        row = session.get(DecisionRecord, UUID(record["id"]))
        row.estimated_net_lkr = 1
        with pytest.raises(ImmutableSnapshotError):
            session.commit()
        session.rollback()
        row = session.get(DecisionRecord, UUID(record["id"]))
        row.snapshot = {**row.snapshot, "explanation": "rewritten"}
        with pytest.raises(ImmutableSnapshotError):
            session.commit()
    # Tampering below the ORM is detected by the integrity hash.
    with comparison_app.state.session_factory() as session:
        session.execute(
            text("UPDATE decision_records SET snapshot = :value WHERE id = :id"),
            {"value": '{"tampered": true}', "id": UUID(record["id"]).hex},
        )
        session.commit()
    assert detail(client, record["id"])["snapshot_verified"] is False


def test_outcome_calculation_update_audit_and_versioning(client):
    record = record_for(client, accepted_run(client))
    result = outcome(
        client,
        record["id"],
        sold_at=SOLD,
        market_id=M2,
        quantity_sold_kg="90",
        price_per_kg="230",
        transport_cost_lkr="500",
        other_costs_lkr="200",
        notes="Buyer paid on delivery",
    )
    assert result.status_code == 200, result.text
    reported = result.json()["outcome"]
    assert reported["kind"] == "reported_actual" and reported["status"] == "complete"
    assert reported["missing_fields"] == []
    assert reported["actual_gross_lkr"] == "20700.00"
    assert reported["actual_total_cost_lkr"] == "700.00"
    assert reported["actual_net_lkr"] == "20000.00"
    assert reported["difference_lkr"] == "300.00"
    assert reported["difference_pct"] == "1.52"
    assert reported["followed_recommendation"] is False
    assert reported["market_name"] and reported["version"] == 1
    # Estimates remain separate from reported values.
    assert result.json()["estimate"]["expected_net_proceeds_lkr"] == "19700.00"
    stale = outcome(client, record["id"], expected_version=0, price_per_kg="1")
    assert stale.status_code == 409
    updated = outcome(
        client,
        record["id"],
        expected_version=1,
        sold_at=SOLD,
        market_id=M1,
        quantity_sold_kg="100",
        price_per_kg="190",
        transport_cost_lkr="300",
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert body["outcome"]["version"] == 2
    assert body["outcome"]["actual_net_lkr"] == "18700.00"
    assert body["outcome"]["difference_lkr"] == "-1000.00"
    assert body["outcome"]["followed_recommendation"] is True
    update_event = body["events"][-1]
    assert update_event["kind"] == "outcome_updated" and update_event["actor"] == "farmer"
    assert update_event["details"]["before"]["price_per_kg"] == "230.00"
    assert update_event["details"]["after"]["price_per_kg"] == "190"


def test_missing_and_invalid_outcome_data(client):
    record = record_for(client, accepted_run(client))
    partial = outcome(client, record["id"], price_per_kg="200")
    assert partial.status_code == 200
    reported = partial.json()["outcome"]
    assert reported["status"] == "incomplete"
    assert reported["missing_fields"] == [
        "sold_at",
        "market",
        "quantity_sold_kg",
        "transport_cost_lkr",
    ]
    assert reported["actual_net_lkr"] is None and reported["difference_lkr"] is None
    assert reported["followed_recommendation"] is None
    # Net is calculable before the record is complete; status stays incomplete.
    calculable = outcome(
        client,
        record["id"],
        expected_version=1,
        quantity_sold_kg="10",
        price_per_kg="200",
        transport_cost_lkr="0",
    ).json()["outcome"]
    assert calculable["status"] == "incomplete" and calculable["actual_net_lkr"] == "2000.00"
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    before_harvest = (NOW - timedelta(days=3)).isoformat()
    for bad in (
        {"quantity_sold_kg": "101"},
        {"sold_at": future},
        {"sold_at": before_harvest},
        {"market_id": "unknown-market"},
        {"market_id": M1, "market_name_other": "Roadside buyer"},
        {"price_per_kg": "-1"},
        {"quantity_sold_kg": "0"},
        {"sold_at": "2026-12-01T10:00:00"},
        {"market_name_other": "bad\nname"},
        {"price_per_kg": "1.234"},
        {"actual_net_lkr": "50000"},
    ):
        result = outcome(client, record["id"], expected_version=2, **bad)
        assert result.status_code == 422, (bad, result.text)
    other_market = outcome(
        client, record["id"], expected_version=2, market_name_other="Village collector"
    ).json()["outcome"]
    assert other_market["market_name"] == "Village collector"
    assert other_market["followed_recommendation"] is False


def test_filtering_and_pagination(client, comparison_app):
    first = record_for(client, accepted_run(client))
    pending_run(client)
    pending_run(client)
    assert page(client)["total"] == 3
    first_page = page(client, page_size=2)
    second_page = page(client, page_size=2, page=2)
    assert len(first_page["items"]) == 2 and len(second_page["items"]) == 1
    ids = {row["id"] for row in first_page["items"] + second_page["items"]}
    assert len(ids) == 3
    assert page(client, crop_id="tomato")["total"] == 3
    assert page(client, crop_id="carrot")["total"] == 0
    assert page(client, market_id=M1)["total"] == 3
    assert page(client, market_id=M2)["total"] == 0
    outcome(client, first["id"], market_id=M2, price_per_kg="200")
    # A reported sale market also matches the market filter.
    assert [row["id"] for row in page(client, market_id=M2)["items"]] == [first["id"]]
    today = NOW.astimezone(SL).date()
    assert page(client, date_from=today.isoformat(), date_to=today.isoformat())["total"] == 3
    assert page(client, date_from=(today + timedelta(days=1)).isoformat())["total"] == 0
    assert page(client, date_to=(today - timedelta(days=1)).isoformat())["total"] == 0
    assert page(client, decision="accepted")["total"] == 1
    assert page(client, decision="pending")["total"] == 2
    assert page(client, outcome_status="incomplete")["total"] == 1
    assert page(client, outcome_status="not_recorded")["total"] == 2
    assert page(client, outcome_status="complete")["total"] == 0
    for params in (
        {"page": 0},
        {"page_size": 51},
        {"decision": "sold"},
        {"date_from": "2026-12-10", "date_to": "2026-12-01"},
        {"crop_id": "BAD ID"},
        {"date_from": "yesterday"},
    ):
        assert client.get(BASE, headers=HEADERS, params=params).status_code == 422


def test_empty_history_and_cross_user_access(client):
    assert page(client) == {
        "items": [],
        "total": 0,
        "page": 1,
        "page_size": 20,
        "disclosure": page(client)["disclosure"],
    }
    assert "does not learn" in page(client)["disclosure"]
    record = record_for(client, accepted_run(client))
    assert page(client, OTHER)["total"] == 0
    assert client.get(f"{BASE}/{record['id']}", headers=OTHER).status_code == 404
    assert outcome(client, record["id"], OTHER, price_per_kg="1").status_code == 404
    assert (
        client.post(
            f"{BASE}/{record['id']}/decision",
            headers=OTHER,
            json={"decision": "modified", "note": "not mine"},
        ).status_code
        == 404
    )
    assert client.get(BASE).status_code == 401
    assert client.get(f"{BASE}/{record['id']}").status_code == 401
    assert client.get(f"{BASE}/{uuid4()}", headers=HEADERS).status_code == 404
    assert detail(client, record["id"])["outcome"]["status"] == "not_recorded"


def test_modified_decision_and_one_outcome_per_batch(client):
    first = record_for(client, accepted_run(client))
    second = record_for(client, pending_run(client))
    marked = client.post(
        f"{BASE}/{first['id']}/decision",
        headers=HEADERS,
        json={"decision": "modified", "note": "Sold half at the farm gate"},
    )
    assert marked.status_code == 200
    body = marked.json()
    assert body["decision"] == "modified" and body["decision_note"] == "Sold half at the farm gate"
    assert body["events"][-1]["details"]["from"] == "accepted"
    for bad in ({"decision": "accepted", "note": "x" * 5}, {"decision": "modified"}, {}):
        assert (
            client.post(f"{BASE}/{first['id']}/decision", headers=HEADERS, json=bad).status_code
            == 422
        )
    assert outcome(client, first["id"], price_per_kg="200").status_code == 200
    # The same batch's sale cannot be reported twice under different recommendations.
    assert outcome(client, second["id"], price_per_kg="200").status_code == 409


def test_monitoring_revision_audit_trail(client, comparison_app):
    run_id = accepted_run(client)
    monitor = client.post(
        "/api/v1/monitoring", headers=HEADERS, json={"agent_run_id": run_id}
    ).json()
    add_price(comparison_app)
    assert tick(comparison_app)["outcomes"] == ["revision_proposed"]
    items = page(client)["items"]
    # The monitoring-reinvoked agent run is internal, not a separate farmer recommendation.
    assert len(items) == 2
    with comparison_app.state.session_factory() as session:
        assert (
            session.scalar(
                select(func.count()).select_from(AgentRun).where(AgentRun.origin == "monitoring")
            )
            == 1
        )
    original = next(row for row in items if row["agent_run_id"] == run_id)
    revised = next(row for row in items if row["source_type"] == "monitor_revision")
    assert revised["previous_record_id"] == original["id"]
    assert revised["estimate"]["market_id"] == M2
    assert revised["estimate"]["expected_net_proceeds_lkr"] == "25700.00"
    assert revised["decision"] == "pending" and revised["monitor_id"] == monitor["id"]
    revision_id = client.get(f"/api/v1/monitoring/{monitor['id']}", headers=HEADERS).json()[
        "pending_revision"
    ]["id"]
    client.post(
        f"/api/v1/monitoring/{monitor['id']}/revisions/{revision_id}/decision",
        headers=HEADERS,
        json={"action": "accept"},
    )
    revised_detail = detail(client, revised["id"])
    assert revised_detail["decision"] == "accepted"
    assert revised_detail["snapshot"]["revision"]["baseline_net_lkr"] == "19700.00"
    original_detail = detail(client, original["id"])
    assert original_detail["superseded_by_id"] == revised["id"]
    assert original_detail["decision"] == "accepted"
    assert original_detail["events"][-1]["kind"] == "superseded"
    assert original_detail["snapshot_verified"] and revised_detail["snapshot_verified"]


def test_history_failure_never_breaks_runs_and_is_backfilled(client, comparison_app, monkeypatch):
    import app.services.decision_history as history

    original = history.capture_run

    def broken(*args, **kwargs):
        raise RuntimeError("history store offline")

    monkeypatch.setattr(history, "capture_run", broken)
    run_id = pending_run(client)
    run = client.get(f"/api/v1/agent/runs/{run_id}", headers=HEADERS).json()
    assert run["status"] == "completed"
    with comparison_app.state.session_factory() as session:
        assert session.scalar(select(func.count()).select_from(DecisionRecord)) == 0
    monkeypatch.setattr(history, "capture_run", original)
    assert record_for(client, run_id)["produce_batch_id"] == str(BATCH)
