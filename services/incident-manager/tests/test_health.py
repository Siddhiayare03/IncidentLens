def test_health_returns_ok(client):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "incident-manager", "version": "0.11.0"}


def test_ready_returns_ready_when_database_answers(client):
    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "service": "incident-manager"}


def test_ready_returns_503_when_database_is_down(client_without_database):
    response = client_without_database.get("/ready")

    assert response.status_code == 503
    assert response.json() == {"detail": "Database unreachable"}


def test_health_stays_ok_when_database_is_down(client_without_database):
    # Liveness must not depend on the database: restarting the pod wouldn't fix Postgres.
    assert client_without_database.get("/health").status_code == 200


def test_api_returns_503_not_500_when_database_is_down(client_without_database):
    response = client_without_database.get("/incidents")

    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable, try again later"}
