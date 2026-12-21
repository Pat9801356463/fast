import os

# Tests wipe their database, so they never read DATABASE_URL.
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://app:app@localhost:5432/insurance_test"
)
os.environ["SERVICE_TOKEN"] = "test-token"

from datetime import date, timedelta

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.db import SessionLocal, engine
from app.main import app
from app.models import Base, Customer, Policy, Vehicle

AS_OF = date(2026, 12, 17)


@pytest.fixture(scope="session", autouse=True)
def schema():
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    command.upgrade(Config("alembic.ini"), "head")


@pytest.fixture(autouse=True)
def clean(schema):
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


@pytest.fixture
def session():
    with SessionLocal() as s:
        yield s


@pytest.fixture
def client():
    return TestClient(app, headers={"Authorization": "Bearer test-token"})


@pytest.fixture
def make_policy(session):
    counter = iter(range(1, 1000))

    def make(*, days=15, consent=True, dnc=False, status="active", policy_type="comprehensive", vehicle=None):
        n = next(counter)
        if vehicle is None:
            customer = Customer(name=f"C{n}", phone=f"+9160000{n:05d}", consent=consent, do_not_call=dnc)
            vehicle = Vehicle(customer=customer, registration_number=f"BR01AA{n:04d}")
        policy = Policy(
            vehicle=vehicle,
            insurer="Demo",
            policy_number=f"P{n}",
            policy_type=policy_type,
            status=status,
            expiry_date=AS_OF + timedelta(days=days),
        )
        session.add(policy)
        session.commit()
        return policy

    return make
