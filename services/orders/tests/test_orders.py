import pytest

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
