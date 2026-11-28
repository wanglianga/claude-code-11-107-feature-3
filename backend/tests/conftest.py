import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

os.environ["DATABASE_URL"] = "postgresql+psycopg://ccdev:ccdev@127.0.0.1:5432/dining_test"

from app.database import SessionLocal, engine, init_db  # noqa: E402
from app.seed import seed  # noqa: E402
from app.main import app  # noqa: E402

TABLES = [
    "billing_gateway_txns",
    "billing_refunds",
    "billing_payments",
    "billing_confirmations",
    "billing_claims",
    "billing_shares",
    "billing_plans",
    "billing_diners",
    "idempotency_records",
    "event_log",
    "disposal_tasks",
    "work_items",
    "order_lines",
    "order_rounds",
    "dining_sessions",
    "menu_dishes",
    "staff",
    "sim_clock",
]


def _ensure_test_db():
    import psycopg
    conn = psycopg.connect(
        "postgresql://ccdev:ccdev@127.0.0.1:5432/postgres", autocommit=True
    )
    cur = conn.execute("SELECT 1 FROM pg_database WHERE datname='dining_test'")
    if cur.fetchone() is None:
        conn.execute("CREATE DATABASE dining_test OWNER ccdev")
    conn.close()


_ensure_test_db()
init_db()
seed()


@pytest.fixture
def client():
    db = SessionLocal()
    for t in TABLES:
        db.execute(text(f"TRUNCATE TABLE {t} RESTART IDENTITY CASCADE"))
    db.commit()
    db.close()
    seed()
    with TestClient(app) as c:
        yield c


@pytest.fixture
def tokens(client):
    def login(username):
        r = client.post("/api/auth/login", json={"username": username, "password": "123456"})
        assert r.status_code == 200, r.text
        return r.json()["token"]

    return {
        "chef_hot": login("chef_hot"),
        "chef_hot2": login("chef_hot2"),
        "chef_stm": login("chef_stm"),
        "chef_cld": login("chef_cld"),
        "runner_a": login("runner_a"),
        "runner_b": login("runner_b"),
        "manager": login("manager"),
    }


def h(token, key=None):
    headers = {"Authorization": f"Bearer {token}"}
    if key:
        headers["Idempotency-Key"] = key
    return headers


def make_session(client, table_no="A1"):
    r = client.post("/api/sessions", json={"physical_table_no": table_no})
    assert r.status_code == 200, r.text
    return r.json()


def confirm_round(client, session_id, lines, policy="batch"):
    r = client.post(
        f"/api/sessions/{session_id}/confirm",
        json={"dispatch_policy": policy, "lines": lines},
    )
    assert r.status_code == 200, r.text
    return r.json()


def dish(client, code):
    r = client.get("/api/dishes")
    return next(d for d in r.json() if d["code"] == code)


def advance(client, seconds):
    r = client.post("/api/clock/advance", json={"seconds": seconds})
    assert r.status_code == 200, r.text
    return r.json()
