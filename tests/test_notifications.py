"""Feature 11: farmer notifications and alerts (in-app delivery, preferences, de-duplication)."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, select
from test_comparisons import BATCH, HEADERS, M2, A, comparison_app
from test_monitoring import accepted_run, add_price, client, tick

from app.models import MarketPriceObservation, MonitoredRecommendation, Notification
from app.services.notification import NotificationCenter

assert comparison_app and client
OTHER = {"Authorization": "Bearer b"}


def listing(client, headers=HEADERS, **params):
    result = client.get("/api/v1/notifications", headers=headers, params=params)
    assert result.status_code == 200, result.text
    return result.json()


def unread(client, headers=HEADERS):
    return client.get("/api/v1/notifications/unread-count", headers=headers).json()["unread_count"]


def count(app, *where):
    with app.state.session_factory() as session:
        return session.scalar(select(func.count()).select_from(Notification).where(*where))


def start_monitor(client):
    result = client.post(
        "/api/v1/monitoring", headers=HEADERS, json={"agent_run_id": accepted_run(client)}
    )
    assert result.status_code == 201, result.text
    return result.json()


def test_recommendation_created_notification_and_ownership(client):
    run_id = accepted_run(client)
    page = listing(client)
    assert page["total"] == 1 and page["unread_count"] == 1 and unread(client) == 1
    item = page["items"][0]
    assert item["category"] == "recommendation_created"
    assert item["severity"] == "info" and item["read"] is False
    assert item["entity_type"] == "agent_run" and item["entity_id"] == run_id
    assert item["link"] == f"/recommendations/{run_id}"
    assert item["produce_batch_id"] == str(BATCH)
    assert "Dambulla" in item["message"]
    # The linked resource opens for its owner.
    assert client.get(f"/api/v1/agent/runs/{run_id}", headers=HEADERS).status_code == 200
    # Another farmer cannot list, count or mark the notification.
    assert listing(client, OTHER) == {
        "items": [],
        "total": 0,
        "unread_count": 0,
        "page": 1,
        "page_size": 20,
    }
    assert unread(client, OTHER) == 0
    assert client.post(f"/api/v1/notifications/{item['id']}/read", headers=OTHER).status_code == 404
    assert client.post("/api/v1/notifications/read-all", headers=OTHER).json()["updated"] == 0
    assert unread(client) == 1
    assert client.get("/api/v1/notifications").status_code == 401
    assert client.post(f"/api/v1/notifications/{item['id']}/read").status_code == 401


def test_mark_read_persists_and_mark_all(client, comparison_app):
    accepted_run(client)
    accepted_run(client)
    assert unread(client) == 2
    first = listing(client)["items"][0]
    marked = client.post(f"/api/v1/notifications/{first['id']}/read", headers=HEADERS)
    assert marked.status_code == 200 and marked.json()["read"] is True
    read_at = marked.json()["read_at"]
    # Idempotent and persisted across reloads.
    again = client.post(f"/api/v1/notifications/{first['id']}/read", headers=HEADERS)
    assert again.json()["read_at"] == read_at
    assert unread(client) == 1
    assert listing(client, unread_only="true")["total"] == 1
    assert next(row for row in listing(client)["items"] if row["id"] == first["id"])["read"]
    result = client.post("/api/v1/notifications/read-all", headers=HEADERS).json()
    assert result == {"updated": 1, "unread_count": 0}
    assert unread(client) == 0
    assert client.post(f"/api/v1/notifications/{uuid4()}/read", headers=HEADERS).status_code == 404
    assert client.post("/api/v1/notifications/not-a-uuid/read", headers=HEADERS).status_code == 422
    for params in ({"page": 0}, {"page_size": 51}, {"category": "selling"}):
        assert (
            client.get("/api/v1/notifications", headers=HEADERS, params=params).status_code == 422
        )


def test_better_market_and_duplicate_events_create_one_alert(client, comparison_app):
    monitor = start_monitor(client)
    before = count(comparison_app)
    add_price(comparison_app)
    tick(comparison_app)
    tick(comparison_app)
    client.post(f"/api/v1/monitoring/{monitor['id']}/check", headers=HEADERS)
    alerts = listing(client, category="better_market")["items"]
    assert len(alerts) == 1
    assert alerts[0]["link"] == "/monitoring" and alerts[0]["entity_id"] == monitor["id"]
    assert alerts[0]["severity"] == "success"
    assert "Meegoda" in alerts[0]["message"]
    # The agent run reinvoked by monitoring does not add a "recommendation created" alert.
    assert count(comparison_app) == before + 1
    # Direct duplicate publish with the same event key is ignored.
    with comparison_app.state.session_factory() as session:
        center = NotificationCenter(session)
        fields = dict(
            user_id=A,
            category="data_unavailable",
            dedupe_key="test:event",
            title="t",
            message="m",
            entity_type="monitor",
            entity_id=UUID(monitor["id"]),
        )
        assert center.publish(**fields) is not None
        assert center.publish(**fields) is None
        session.commit()
    assert count(comparison_app, Notification.dedupe_key == "test:event") == 1


def test_monitoring_completed_and_data_unavailable(client, comparison_app):
    monitor = start_monitor(client)
    with comparison_app.state.session_factory() as session:
        for row in session.scalars(select(MarketPriceObservation)).all():
            row.observed_at = datetime.now(UTC) - timedelta(days=10)
        session.commit()
    client.post(f"/api/v1/monitoring/{monitor['id']}/check", headers=HEADERS)
    client.post(f"/api/v1/monitoring/{monitor['id']}/check", headers=HEADERS)
    unavailable = listing(client, category="data_unavailable")["items"]
    assert len(unavailable) == 1 and unavailable[0]["severity"] == "warning"
    with comparison_app.state.session_factory() as session:
        row = session.get(MonitoredRecommendation, UUID(monitor["id"]))
        row.monitor_until = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    tick(comparison_app)
    tick(comparison_app)
    completed = listing(client, category="monitoring_completed")["items"]
    assert len(completed) == 1 and completed[0]["link"] == "/monitoring"
    assert "expired" in completed[0]["title"].lower()


def test_farmer_stop_does_not_alert(client, comparison_app):
    monitor = start_monitor(client)
    client.post(f"/api/v1/monitoring/{monitor['id']}/stop", headers=HEADERS, json={"version": 0})
    assert listing(client, category="monitoring_completed")["total"] == 0


def test_deadline_reminder_respects_lead_time_once(client, comparison_app):
    # Batch deadline is 48 h away; the default 24 h lead does not alert yet.
    assert listing(client, category="deadline_approaching")["total"] == 0
    prefs = client.get("/api/v1/notifications/preferences", headers=HEADERS).json()
    assert prefs["deadline_lead_hours"] == 24 and prefs["available_external_channels"] == []
    updated = client.put(
        "/api/v1/notifications/preferences",
        headers=HEADERS,
        json={
            k: v for k, v in prefs.items() if k not in ("available_external_channels", "updated_at")
        }
        | {"deadline_lead_hours": 72},
    )
    assert updated.status_code == 200 and updated.json()["deadline_lead_hours"] == 72
    items = listing(client, category="deadline_approaching")["items"]
    assert len(items) == 1
    assert items[0]["link"] == f"/produce/{BATCH}" and items[0]["entity_type"] == "produce_batch"
    tick(comparison_app)
    assert listing(client, category="deadline_approaching")["total"] == 1
    assert client.get(f"/api/v1/produce/{BATCH}", headers=HEADERS).status_code == 200


def test_preferences_validation_isolation_and_muting(client, comparison_app):
    base = {
        "recommendation_created": False,
        "better_market": True,
        "deadline_approaching": True,
        "monitoring_completed": True,
        "data_unavailable": True,
        "deadline_lead_hours": 24,
        "external_enabled": False,
    }
    for bad in (
        base | {"deadline_lead_hours": 0},
        base | {"deadline_lead_hours": 169},
        base | {"sms": True},
        {"better_market": True},
        base | {"better_market": "maybe"},
    ):
        assert (
            client.put("/api/v1/notifications/preferences", headers=HEADERS, json=bad).status_code
            == 422
        )
    assert (
        client.put("/api/v1/notifications/preferences", headers=HEADERS, json=base).status_code
        == 200
    )
    assert (
        client.get("/api/v1/notifications/preferences", headers=HEADERS).json()[
            "recommendation_created"
        ]
        is False
    )
    assert (
        client.get("/api/v1/notifications/preferences", headers=OTHER).json()[
            "recommendation_created"
        ]
        is True
    )
    accepted_run(client)
    assert listing(client)["total"] == 0
    assert client.put("/api/v1/notifications/preferences", json=base).status_code == 401


def test_external_channel_failure_keeps_in_app_delivery(client, comparison_app):
    class Broken:
        name = "broken"

        def deliver(self, notification):
            raise ConnectionError("provider offline")

    class Recorder:
        name = "recorder"
        seen = []

        def deliver(self, notification):
            self.seen.append(notification.id)

    with comparison_app.state.session_factory() as session:
        center = NotificationCenter(session, channels=[Broken(), Recorder()])
        fields = dict(
            user_id=A,
            category="better_market",
            title="t",
            message="m",
            entity_type="produce_batch",
            entity_id=BATCH,
        )
        muted = center.publish(dedupe_key="ext:1", **fields)
        assert muted.delivery == {"in_app": "delivered"}  # External opt-in is off by default.
        client.put(
            "/api/v1/notifications/preferences",
            headers=HEADERS,
            json={
                "recommendation_created": True,
                "better_market": True,
                "deadline_approaching": True,
                "monitoring_completed": True,
                "data_unavailable": True,
                "deadline_lead_hours": 24,
                "external_enabled": True,
            },
        )
        session.expire_all()
        row = center.publish(dedupe_key="ext:2", **fields)
        session.commit()
        assert row.delivery == {"in_app": "delivered", "broken": "failed", "recorder": "delivered"}
        assert Recorder.seen == [row.id]
    assert unread(client) >= 2


def test_notification_failure_never_breaks_recommendation(client, comparison_app, monkeypatch):
    def broken(self, **kwargs):
        raise RuntimeError("notification store offline")

    monkeypatch.setattr(NotificationCenter, "publish", broken)
    run_id = accepted_run(client)
    assert client.get(f"/api/v1/agent/runs/{run_id}", headers=HEADERS).json()["status"] == (
        "completed"
    )
    assert count(comparison_app) == 0
    assert M2  # Candidate fixture remains available for other tests.
