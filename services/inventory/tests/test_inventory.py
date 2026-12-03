import pytest


def test_list_items_returns_sample_items(client):
    response = client.get("/inventory")

    assert response.status_code == 200
    item_ids = [item["item_id"] for item in response.json()]
    assert item_ids == ["item-001", "item-002", "item-003"]


def test_get_item_returns_item(client):
    response = client.get("/inventory/item-001")

    assert response.status_code == 200
    assert response.json() == {"item_id": "item-001", "name": "Keyboard", "quantity": 50}


def test_get_unknown_item_returns_404(client):
    response = client.get("/inventory/item-999")

    assert response.status_code == 404
    assert response.json()["detail"] == "Item 'item-999' not found"


def test_put_updates_existing_item_stock(client):
    response = client.put("/inventory/item-001", json={"name": "Keyboard", "quantity": 7})

    assert response.status_code == 200
    assert client.get("/inventory/item-001").json()["quantity"] == 7


def test_put_creates_new_item(client):
    response = client.put("/inventory/item-004", json={"name": "Webcam", "quantity": 0})

    assert response.status_code == 200
    assert response.json() == {"item_id": "item-004", "name": "Webcam", "quantity": 0}
    assert len(client.get("/inventory").json()) == 4


@pytest.mark.parametrize(
    "bad_body",
    [
        {"name": "Keyboard", "quantity": -1},
        {"name": "", "quantity": 5},
        {"name": "Keyboard"},
        {"quantity": 5},
    ],
)
def test_put_rejects_invalid_input(client, bad_body):
    response = client.put("/inventory/item-001", json=bad_body)

    assert response.status_code == 422


def test_tests_do_not_share_state(client):
    # A previous test changed item-001 to 7; a fresh store must still have 50.
    assert client.get("/inventory/item-001").json()["quantity"] == 50
