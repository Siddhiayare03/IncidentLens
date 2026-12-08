"""Locust load test for the three IncidentLens services.

What it does: simulated users send the same kinds of requests as the traffic generator
(deploy/traffic/traffic-generator.yaml), only many more of them. One user class per
service, so the load is split evenly: with 30 users, 10 hit orders, 10 payments, 10 inventory.

Each simulated user waits 0.2-1.0 s between requests (about 1.7 requests/s per user).

Expected client errors (404 for a missing order, 422 for an invalid payment) are marked as
SUCCESS here, exactly like the availability SLO counts them (docs/slo.md). Only 5xx answers,
timeouts and refused connections are failures.

Configuration (environment variables, all optional):
    ORDERS_URL, PAYMENTS_URL, INVENTORY_URL  Service addresses. Defaults: the in-cluster names.
    LOAD_PROFILE      "step" = raise the load in stages (see StepLoad); anything else = the
                      plain -u / -r / -t values from the command line.
    STEP_USERS        Users per stage, e.g. "10,25,50,100" (default). Capped at MAX_USERS.
    STEP_SECONDS      Length of each stage in seconds (default 180).

Guide: docs/load-testing.md
"""

import os

from locust import HttpUser, LoadTestShape, between, task

MAX_USERS = 100  # safety cap for this laptop cluster (docs/load-testing.md, "Safety")

# A UUID that never exists: GET returns 404, which is a correct answer.
MISSING_ID = "00000000-0000-0000-0000-000000000000"


def expect(response, *ok_statuses: int) -> None:
    """Mark the request as a success only if the status is one we expect."""
    if response.status_code in ok_statuses:
        response.success()
    else:
        response.failure(f"unexpected status {response.status_code}")


class OrdersUser(HttpUser):
    host = os.getenv("ORDERS_URL", "http://orders:8001")
    wait_time = between(0.2, 1.0)

    @task(10)
    def list_orders(self) -> None:
        with self.client.get("/orders", name="/orders", catch_response=True) as r:
            expect(r, 200)

    @task(2)
    def missing_order(self) -> None:
        with self.client.get(
            f"/orders/{MISSING_ID}", name="/orders/{id} (404)", catch_response=True
        ) as r:
            expect(r, 404)

    @task(1)
    def create_order(self) -> None:
        # Real write to PostgreSQL. Rare on purpose: ~5 % of orders requests.
        # customer_id "loadtest" marks the rows created by load tests.
        order = {"customer_id": "loadtest", "item_id": "item-001", "quantity": 1}
        with self.client.post(
            "/orders", json=order, name="/orders", catch_response=True
        ) as r:
            expect(r, 201)


class PaymentsUser(HttpUser):
    host = os.getenv("PAYMENTS_URL", "http://payments:8002")
    wait_time = between(0.2, 1.0)

    @task(10)
    def list_payments(self) -> None:
        with self.client.get("/payments", name="/payments", catch_response=True) as r:
            expect(r, 200)

    @task(2)
    def invalid_payment(self) -> None:
        # No valid payments are created: payments keeps them in memory and GET /payments
        # returns all of them, so thousands of test payments would slow the service down
        # and use its memory (128 MiB limit) instead of measuring it.
        with self.client.post(
            "/payments", json={}, name="/payments (422)", catch_response=True
        ) as r:
            expect(r, 422)


class InventoryUser(HttpUser):
    host = os.getenv("INVENTORY_URL", "http://inventory:8003")
    wait_time = between(0.2, 1.0)

    @task(10)
    def list_inventory(self) -> None:
        with self.client.get("/inventory", name="/inventory", catch_response=True) as r:
            expect(r, 200)

    @task(2)
    def get_item(self) -> None:
        with self.client.get(
            "/inventory/item-001", name="/inventory/{id}", catch_response=True
        ) as r:
            expect(r, 200)


def parse_stages(users: str, seconds: int) -> list[tuple[int, int]]:
    """Turn "10,25,50" into [(end_second, users), ...], capping users at MAX_USERS."""
    counts = [min(int(u), MAX_USERS) for u in users.split(",") if u.strip()]
    if not counts or any(c < 1 for c in counts):
        raise ValueError(f"STEP_USERS must be positive numbers, got {users!r}")
    if seconds < 30:
        raise ValueError(f"STEP_SECONDS must be at least 30, got {seconds}")
    return [(seconds * (i + 1), c) for i, c in enumerate(counts)]


if os.getenv("LOAD_PROFILE") == "step":
    # Defined only when asked for: Locust uses a LoadTestShape automatically if the
    # locustfile contains one, and then ignores -u, -r and -t.

    class StepLoad(LoadTestShape):
        """Raise the number of users stage by stage, then stop.

        Each stage is long enough for Prometheus' 2-minute rates to settle, so every stage
        gets its own row in the capacity table (scripts/loadtest/loadtest.ps1).
        """

        stages = parse_stages(
            os.getenv("STEP_USERS", "10,25,50,100"), int(os.getenv("STEP_SECONDS", "180"))
        )

        def tick(self):
            run_time = self.get_run_time()
            for end, users in self.stages:
                if run_time < end:
                    # Second value: users started per second while ramping up.
                    return users, max(1, users // 10)
            return None  # all stages done: Locust stops
