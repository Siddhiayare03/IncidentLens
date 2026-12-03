import pytest

VALID_PAYMENT = {"order_id": "ord-001", "amount": "499.99", "currency": "INR"}


def test_create_payment_returns_201_with_generated_fields(client):
    response = client.post("/payments", json=VALID_PAYMENT)

    assert response.status_code == 201
    body = response.json()
    assert body["order_id"] == "ord-001"
    assert body["amount"] == "499.99"
    assert body["currency"] == "INR"
    assert body["status"] == "completed"
    assert body["id"]
    assert body["created_at"]


def test_create_payment_defaults_currency_to_inr(client):
    response = client.post("/payments", json={"order_id": "ord-001", "amount": "10"})

    assert response.status_code == 201
    assert response.json()["currency"] == "INR"


def test_get_payment_returns_created_payment(client):
    created = client.post("/payments", json=VALID_PAYMENT).json()

    response = client.get(f"/payments/{created['id']}")

    assert response.status_code == 200
    assert response.json() == created


def test_list_payments_returns_all_created_payments(client):
    assert client.get("/payments").json() == []

    client.post("/payments", json=VALID_PAYMENT)

    assert len(client.get("/payments").json()) == 1


def test_get_unknown_payment_returns_404(client):
    response = client.get("/payments/does-not-exist")

    assert response.status_code == 404
    assert response.json()["detail"] == "Payment 'does-not-exist' not found"


@pytest.mark.parametrize(
    "bad_field",
    [
        {"amount": "0"},
        {"amount": "-5"},
        {"amount": "100000.01"},
        {"amount": "10.999"},
        {"currency": "GBP"},
        {"order_id": ""},
    ],
)
def test_create_payment_rejects_invalid_input(client, bad_field):
    response = client.post("/payments", json={**VALID_PAYMENT, **bad_field})

    assert response.status_code == 422
