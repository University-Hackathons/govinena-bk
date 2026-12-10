"""Feature 13: farmer dashboard aggregates."""

from datetime import datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from test_comparisons import HEADERS, M1, M2, NOW, A, B, comparison_app, observation
from test_monitoring import accepted_run, add_price, client, tick

from app.models import FarmerProfile, MonitoredRecommendation, Notification, ProduceBatch
from app.schemas.prices import SL

assert comparison_app and client
OTHER = {"Authorization": "Bearer b"}
URL = "/api/v1/dashboard/summary"


def summary(client, headers=HEADERS):
    result = client.get(URL, headers=headers)
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "private, no-store"
    return result.json()


def batch(session, farmer=A, crop="tomato", kg="10", status="available", sell_by_hours=48):
    row = ProduceBatch(
        id=uuid4(),
        farmer_id=farmer,
        crop_id=crop,
        quantity_kg=Decimal(kg),
        harvested_at=NOW - timedelta(days=1),
        sell_by=NOW + timedelta(hours=sell_by_hours),
        source_district="Kandy",
        source_town="Gampola",
        status=status,
        archived_at=NOW if status == "archived" else None,
    )
    session.add(row)
    return row


def notify(session, user, read=False, days_ago=0):
    session.add(
        Notification(
            id=uuid4(),
            user_id=user,
            category="recommendation_created",
            severity="info",
            title="Test",
            message="Test notification",
            entity_type="agent_run",
            entity_id=uuid4(),
            dedupe_key=uuid4().hex,
            delivery={},
            created_at=NOW - timedelta(days=days_ago),
            read_at=NOW if read else None,
        )
    )


def add_profile_b(session):
    session.add(
        FarmerProfile(
            user_id=B,
            full_name="Other farmer",
            district="Matale",
            town="Dambulla",
            preferred_language="en",
            transport_mode="hired_vehicle",
            preferred_market_ids=[],
            vehicle_capacity_kg=500,
            estimated_transport_rate=20,
        )
    )
    session.commit()


def test_new_account_without_profile_gets_empty_onboarding_summary(client):
    body = summary(client, OTHER)
    assert body["has_profile"] is False
    assert body["produce"] == {
        "active_batches": 0,
        "past_sell_by": 0,
        "by_crop": [],
        "next_sell_by": [],
    }
    assert body["monitoring"] == {"active": 0, "items": []}
    assert body["recommendations"] == {"total": 0, "accepted": 0, "recent": []}
    assert body["notifications"] == {"unread": 0, "last_7_days": 0}
    outcomes = body["outcomes"]
    assert outcomes["recorded"] == 0 and outcomes["with_calculated_net"] == 0
    # No data means null, never a misleading zero total or average.
    assert outcomes["total_reported_net_lkr"] is None
    assert outcomes["average_difference_lkr"] is None
    assert body["price_trends"]["series"] == []


def test_aggregates_match_database_records(client, comparison_app):
    with comparison_app.state.session_factory() as session:
        batch(session, kg="25.5", status="reserved")
        batch(session, crop="carrot", kg="40", sell_by_hours=-2)
        batch(session, kg="999", status="sold")
        batch(session, kg="999", status="archived")
        batch(session, kg="999", status="expired")
        notify(session, A, read=True, days_ago=10)
        notify(session, A, days_ago=1)
        session.commit()
    run_id = accepted_run(client)
    monitor = client.post("/api/v1/monitoring", headers=HEADERS, json={"agent_run_id": run_id})
    assert monitor.status_code in (200, 201), monitor.text
    add_price(comparison_app)
    assert tick(comparison_app)["outcomes"] == ["revision_proposed"]
    record = client.get("/api/v1/decision-history", headers=HEADERS).json()["items"]
    original = next(row for row in record if row["agent_run_id"] == run_id)
    saved = client.put(
        f"/api/v1/decision-history/{original['id']}/outcome",
        headers=HEADERS,
        json={
            "quantity_sold_kg": "100",
            "price_per_kg": "210",
            "transport_cost_lkr": "300",
            "market_id": M1,
        },
    )
    assert saved.status_code == 200, saved.text

    body = summary(client)
    assert body["has_profile"] is True
    produce = body["produce"]
    with comparison_app.state.session_factory() as session:
        active = session.scalars(
            select(ProduceBatch).where(
                ProduceBatch.farmer_id == A, ProduceBatch.status.in_(("available", "reserved"))
            )
        ).all()
        unread = session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.user_id == A, Notification.read_at.is_(None))
        )
        recent = session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.user_id == A, Notification.created_at >= NOW - timedelta(days=7))
        )
        monitors = session.scalar(
            select(func.count())
            .select_from(MonitoredRecommendation)
            .where(MonitoredRecommendation.farmer_id == A)
        )
    assert produce["active_batches"] == len(active) == 3
    assert produce["past_sell_by"] == 1
    by_crop = {row["crop_id"]: row for row in produce["by_crop"]}
    assert set(by_crop) == {"tomato", "carrot"}
    assert by_crop["tomato"]["batches"] == 2
    assert Decimal(by_crop["tomato"]["available_kg"]) == Decimal("100")
    assert Decimal(by_crop["tomato"]["reserved_kg"]) == Decimal("25.5")
    assert Decimal(by_crop["carrot"]["available_kg"]) == Decimal("40")
    assert produce["by_crop"][0]["crop_id"] == "tomato"  # Largest active quantity first.
    soonest = produce["next_sell_by"][0]
    assert soonest["crop_name"] == "Carrot" and soonest["past_sell_by"] is True
    assert len(produce["next_sell_by"]) == 3

    assert body["monitoring"]["active"] == monitors == 1
    item = body["monitoring"]["items"][0]
    assert item["market_name"] and item["has_pending_revision"] is True
    assert item["expected_net_proceeds_lkr"] == "19700.00"

    recommendations = body["recommendations"]
    # The internal monitoring run is not counted as a farmer recommendation.
    assert recommendations["total"] == 1 and recommendations["accepted"] == 1
    assert recommendations["recent"][0]["id"] == run_id
    assert recommendations["recent"][0]["expected_net_proceeds_lkr"] == "19700.00"

    assert body["notifications"] == {"unread": unread, "last_7_days": recent}
    assert unread >= 1

    outcomes = body["outcomes"]
    assert outcomes["recorded"] == 1 and outcomes["incomplete"] == 1
    assert outcomes["with_calculated_net"] == 1
    assert outcomes["total_reported_net_lkr"] == "20700.00"
    assert outcomes["average_difference_lkr"] == "1000.00"
    assert outcomes["followed_recommendation"] == 1 and outcomes["with_market_reported"] == 1


def test_price_trends_use_verified_observations_and_leave_gaps(client, comparison_app):
    with comparison_app.state.session_factory() as session:
        batch(session, crop="carrot", kg="5")
        day = datetime.combine((NOW - timedelta(days=3)).astimezone(SL).date(), time(12), SL)
        for market, price, minutes in ((M1, "100", 0), (M2, "140", 30), (M2, "120", 60)):
            observation(session, market, price, observed_at=day + timedelta(minutes=minutes))
        observation(session, M1, "999", hours=24 * 5, price_type="retail")
        observation(session, M1, None, hours=24 * 6)
        observation(session, M1, "50", hours=24 * 45)
        observation(session, M1, "999", hours=-5)
        observation(session, M1, "80", hours=24 * 2, crop_id="carrot")
        observation(session, M1, "70", hours=24, crop_id="cabbage")
        session.commit()
    trends = summary(client)["price_trends"]
    assert trends["price_type"] == "wholesale" and trends["truncated"] is False
    series = {row["crop_id"]: row for row in trends["series"]}
    # Only crops with active produce are charted.
    assert set(series) == {"tomato", "carrot"}
    tomato = series["tomato"]
    assert tomato["markets"] == 2
    days = {point["date"]: point for point in tomato["points"]}
    three_days_ago = (NOW - timedelta(days=3)).astimezone(SL).date().isoformat()
    point = days[three_days_ago]
    assert point == {
        "date": three_days_ago,
        "median_price_per_kg": "120.00",
        "min_price_per_kg": "100.00",
        "max_price_per_kg": "140.00",
        "observations": 3,
    }
    # Retail, missing prices, out-of-window and future observations are excluded; missing
    # days are omitted rather than filled with zero.
    assert all(Decimal(row["max_price_per_kg"]) < 999 for row in tomato["points"])
    assert all(Decimal(row["min_price_per_kg"]) > 50 for row in tomato["points"])
    assert tomato["observation_days"] == len(tomato["points"]) <= 3
    assert all(row["observations"] > 0 for row in tomato["points"])
    assert [row["median_price_per_kg"] for row in series["carrot"]["points"]] == ["80.00"]


def test_crop_with_no_observations_returns_empty_series(client, comparison_app):
    with comparison_app.state.session_factory() as session:
        batch(session, crop="brinjal", kg="5")
        session.commit()
    series = {row["crop_id"]: row for row in summary(client)["price_trends"]["series"]}
    assert series["brinjal"] == {
        "crop_id": "brinjal",
        "crop_name": series["brinjal"]["crop_name"],
        "markets": 0,
        "observation_days": 0,
        "points": [],
    }


def test_farmers_only_see_their_own_statistics(client, comparison_app):
    accepted_run(client)
    with comparison_app.state.session_factory() as session:
        add_profile_b(session)
        batch(session, farmer=B, crop="cabbage", kg="7")
        notify(session, B)
        notify(session, B)
        session.commit()
    mine, theirs = summary(client), summary(client, OTHER)
    assert theirs["has_profile"] is True
    assert theirs["produce"]["active_batches"] == 1
    assert [row["crop_id"] for row in theirs["produce"]["by_crop"]] == ["cabbage"]
    assert theirs["recommendations"]["total"] == 0
    assert theirs["notifications"]["unread"] == 2
    assert theirs["monitoring"]["active"] == 0
    assert [row["crop_id"] for row in mine["produce"]["by_crop"]] == ["tomato"]
    assert mine["recommendations"]["total"] == 1
    assert "cabbage" not in {row["crop_id"] for row in mine["price_trends"]["series"]}


def test_unauthorized_and_storage_failure(client, monkeypatch):
    assert client.get(URL).status_code == 401
    assert client.get(URL, headers={"Authorization": "Bearer x"}).status_code == 401

    def broken(*args, **kwargs):
        raise OperationalError("SELECT", {}, Exception("db down"))

    monkeypatch.setattr("app.services.dashboard.Dashboard.produce", broken)
    result = client.get(URL, headers=HEADERS)
    assert result.status_code == 503
    assert "db down" not in result.text


def test_query_count_does_not_grow_with_records(client, comparison_app):
    from sqlalchemy import event

    statements = []

    def count(*args):
        statements.append(1)

    engine = comparison_app.state.engine
    accepted_run(client)
    event.listen(engine, "before_cursor_execute", count)
    try:
        summary(client)
        baseline = len(statements)
        with comparison_app.state.session_factory() as session:
            for crop in ("carrot", "cabbage", "brinjal", "tomato", "carrot"):
                batch(session, crop=crop)
            for _ in range(5):
                notify(session, A)
            session.commit()
        statements.clear()
        summary(client)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(statements) == baseline <= 15
