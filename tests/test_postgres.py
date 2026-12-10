"""PostgreSQL integration checks (Feature 15).

Runs only when GOVINENA_TEST_POSTGRES_URL points at an EMPTY, disposable database, e.g.
postgresql+psycopg://postgres:postgres@127.0.0.1:5432/govinena_test (CI provides one).
SQLite-only runs skip these; they exist because dialect differences (such as INSERT rowcount)
are invisible on SQLite.
"""

import os
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select, text

from app.core.config import Settings
from app.db.seed_catalog import seed_catalog
from app.db.session import build_engine, build_session_factory
from app.demo.seed import seed_farmer, seed_prices
from app.main import create_app
from app.models import MarketPriceObservation, User
from app.repositories.prices import PriceRepository

URL = os.environ.get("GOVINENA_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="GOVINENA_TEST_POSTGRES_URL not set")


@pytest.fixture(scope="module")
def migrated():
    os.environ["DATABASE_URL"] = URL
    config = Config("alembic.ini")
    engine = create_engine(URL)
    with engine.begin() as connection:
        tables = inspect(connection).get_table_names()
    assert not set(tables) - {"alembic_version"}, "use an empty, disposable database"
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    yield config
    command.downgrade(config, "base")
    engine.dispose()
    os.environ.pop("DATABASE_URL", None)


def settings(**extra):
    return Settings(_env_file=None, environment="test", database_url=URL, **extra)


def test_empty_database_migrates_to_head_without_drift(migrated):
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from app.db.base import Base

    engine = build_engine(settings())
    with engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
        diff = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    engine.dispose()
    assert diff == []


def test_insert_once_detects_new_and_existing_rows(migrated):
    engine = build_engine(settings())
    with build_session_factory(engine)() as session:
        seed_catalog(session)
        repo = PriceRepository(session)
        user = uuid4()
        session.add(User(id=user, email="pg@example.test"))
        session.commit()
        values = dict(
            id=uuid4(),
            sha256="f" * 64,
            imported_by=user,
            imported_at=datetime.now(UTC),
            filename="x.csv",
            provider="verified_csv_v1",
            verification_note="postgres insert check",
            original_file=b"x",
            accepted=0,
            duplicates=0,
            rejected=0,
        )
        from app.models.prices import PriceImport

        assert repo.insert_once(PriceImport, values, "sha256") is True
        assert repo.insert_once(PriceImport, {**values, "id": uuid4()}, "sha256") is False
        session.rollback()
    engine.dispose()


def test_seed_and_readiness_on_postgres(migrated):
    engine = build_engine(settings())
    admin, farmer = uuid4(), uuid4()
    with build_session_factory(engine)() as session:
        seed_catalog(session)
        session.add_all([User(id=admin, email="a@example.test"), User(id=farmer, email="f@x.test")])
        session.commit()
        first = seed_prices(session, admin, today=date(2026, 12, 10))
        assert first["accepted"] > 0 and not first["replayed"]
        count = session.scalar(select(func.count()).select_from(MarketPriceObservation))
        assert seed_prices(session, admin, today=date(2026, 12, 10))["replayed"] is True
        assert session.scalar(select(func.count()).select_from(MarketPriceObservation)) == count
        assert seed_farmer(session, farmer)["batch_created"]
    engine.dispose()
    application = create_app(
        settings(supabase_url="https://project.supabase.co", supabase_publishable_key="k")
    )
    with TestClient(application) as client:
        body = client.get("/ready").json()
    assert body["status"] == "ready", body
