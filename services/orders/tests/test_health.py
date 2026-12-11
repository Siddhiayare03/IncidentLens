def test_health_returns_ok(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "orders", "version": "1.0.0"}


def test_ready_returns_ready(client):
    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "service": "orders"}


def test_ready_does_not_depend_on_the_database(client_without_database):
    # Deliberate: with the database down, orders stays in the Service and answers 503,
    # so the failures are counted by the SLO (see the /ready docstring in app/main.py).
    assert client_without_database.get("/ready").status_code == 200
