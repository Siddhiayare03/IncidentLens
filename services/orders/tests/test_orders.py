import uuid

import pytest
from sqlalchemy import text

VALID_ORDER = {"customer_id": "cust-001", "item_id": "item-001", "quantity": 2}


def test_create_order_returns_201_with_generated_fields(client):
    response = client.post("/orders", json=VALID_ORDER)

    assert response.status_code == 201
    body = response.json()
    assert body["customer_id"] == "cust-001"
    assert body["quantity"] == 2
    assert body["status"] == "created"
    assert body["id"]
    assert body["created_at"]


def test_get_order_returns_created_order(client):
    created = client.post("/orders", json=VALID_ORDER).json()

    response = client.get(f"/orders/{created['id']}")

    assert response.status_code == 200
    assert response.json() == created


def test_list_orders_starts_empty(client):
    response = client.get("/orders")

    assert response.status_code == 200
    assert response.json() == []


def test_list_orders_returns_all_created_orders(client):
    client.post("/orders", json=VALID_ORDER)
    client.post("/orders", json=VALID_ORDER)

    response = client.get("/orders")

    assert len(response.json()) == 2


def test_get_unknown_order_returns_404(client):
    response = client.get("/orders/does-not-exist")

    assert response.status_code == 404
    assert response.json()["detail"] == "Order 'does-not-exist' not found"


@pytest.mark.parametrize(
    "bad_field",
    [
        {"quantity": 0},
        {"quantity": -1},
        {"quantity": 101},
        {"customer_id": ""},
        {"item_id": ""},
    ],
)
def test_create_order_rejects_invalid_input(client, bad_field):
    response = client.post("/orders", json={**VALID_ORDER, **bad_field})

    assert response.status_code == 422


def test_create_order_rejects_missing_field(client):
    response = client.post("/orders", json={"customer_id": "cust-001"})

    assert response.status_code == 422


# ---------- PostgreSQL (Milestone 4.5) ----------

def test_orders_are_stored_in_the_database(client, engine):
    created = client.post("/orders", json=VALID_ORDER).json()

    with engine.connect() as conn:
        row = conn.execute(text("SELECT customer_id, quantity, status FROM orders WHERE id = :id"),
                           {"id": created["id"]}).one()

    assert tuple(row) == ("cust-001", 2, "created")


def test_get_order_with_a_valid_but_unknown_id_returns_404(client):
    assert client.get("/orders/00000000-0000-0000-0000-000000000000").status_code == 404


def test_list_is_newest_first_and_paged(client):
    ids = [client.post("/orders", json={**VALID_ORDER, "quantity": q}).json()["id"]
           for q in (1, 2, 3)]

    first_page = client.get("/orders?limit=2").json()
    second_page = client.get("/orders?limit=2&offset=2").json()

    assert [o["id"] for o in first_page] == [ids[2], ids[1]]
    assert [o["id"] for o in second_page] == [ids[0]]


def test_list_returns_at_most_50_by_default(client, engine):
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO orders (id, customer_id, item_id, quantity, status, created_at)
            SELECT gen_random_uuid(), 'c', 'i', 1, 'created', now() FROM generate_series(1, 60)
        """))

    assert len(client.get("/orders").json()) == 50


@pytest.mark.parametrize("query", ["limit=0", "limit=201", "offset=-1"])
def test_invalid_paging_is_rejected(client, query):
    assert client.get(f"/orders?{query}").status_code == 422


@pytest.mark.parametrize("request_args", [("get", "/orders"), ("get", f"/orders/{uuid.uuid4()}")])
def test_database_down_answers_503(client_without_database, request_args):
    method, path = request_args

    response = getattr(client_without_database, method)(path)

    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable, try again later"}


def test_create_with_database_down_answers_503(client_without_database):
    response = client_without_database.post("/orders", json=VALID_ORDER)

    assert response.status_code == 503


def test_all_pooled_connections_busy_answers_503(postgres_settings):
    """Connection exhaustion (chaos scenario 4): no free connection within pool_timeout."""
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db import get_session
    from app.main import app

    tiny = create_engine(postgres_settings.database_url(), pool_size=1, max_overflow=0,
                         pool_timeout=0.5)
    busy = tiny.connect()  # takes the only connection and keeps it
    factory = sessionmaker(bind=tiny)

    def session():
        with factory() as s:
            yield s

    app.dependency_overrides[get_session] = session
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get("/orders")
    finally:
        app.dependency_overrides.clear()
        busy.close()
        tiny.dispose()

    assert response.status_code == 503
