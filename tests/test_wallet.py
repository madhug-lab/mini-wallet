import threading
import uuid

from fastapi.testclient import TestClient

import main


# ---------- helpers ----------

def new_user(client, name="User"):
    email = f"{uuid.uuid4().hex[:8]}@test.com"
    r = client.post("/signup", json={"name": name, "email": email})
    assert r.status_code == 201
    return r.json()["id"]


def fund(client, user_id, amount):
    r = client.post(f"/users/{user_id}/deposit", json={"amount": amount})
    assert r.status_code == 200


def balance(client, user_id):
    return client.get(f"/users/{user_id}").json()["balance"]


def send(client, sender, receiver, amount, key=None):
    return client.post(
        "/transfer",
        json={"from_user_id": sender, "to_user_id": receiver, "amount": amount},
        headers={"Idempotency-Key": key or str(uuid.uuid4())},
    )


def history(client, user_id, query=""):
    return client.get(f"/users/{user_id}/transactions{query}")


# ---------- accounts and deposits ----------

def test_signup_rejects_duplicate_email(client):
    body = {"name": "Madhu", "email": "madhu@test.com"}
    assert client.post("/signup", json=body).status_code == 201

    second = client.post("/signup", json=body)
    assert second.status_code == 400
    assert second.json()["detail"] == "Email already registered"


def test_deposit_rejects_zero_and_negative_amounts(client):
    user = new_user(client)
    assert client.post(f"/users/{user}/deposit", json={"amount": 0}).status_code == 422
    assert client.post(f"/users/{user}/deposit", json={"amount": -5}).status_code == 422
    assert balance(client, user) == 0


# ---------- transfers ----------

def test_transfer_moves_money_and_records_transaction(client):
    a = new_user(client, "A")
    b = new_user(client, "B")
    fund(client, a, 10000)

    r = send(client, a, b, 3000)

    assert r.status_code == 201
    body = r.json()
    assert body["sender_balance"] == 7000
    assert body["receiver_balance"] == 3000
    assert balance(client, a) == 7000
    assert balance(client, b) == 3000
    assert history(client, a).json()["total"] == 1


def test_transfer_requires_idempotency_key(client):
    a = new_user(client)
    b = new_user(client)
    fund(client, a, 1000)

    r = client.post(
        "/transfer",
        json={"from_user_id": a, "to_user_id": b, "amount": 100},
    )

    assert r.status_code == 400
    assert balance(client, a) == 1000


def test_transfer_with_insufficient_balance_changes_nothing(client):
    a = new_user(client)
    b = new_user(client)
    fund(client, a, 1000)

    r = send(client, a, b, 5000)

    assert r.status_code == 400
    assert r.json()["detail"] == "Insufficient balance"
    assert balance(client, a) == 1000
    assert balance(client, b) == 0
    assert history(client, a).json()["total"] == 0


def test_cannot_transfer_to_yourself(client):
    a = new_user(client)
    fund(client, a, 1000)

    assert send(client, a, a, 100).status_code == 400
    assert balance(client, a) == 1000


def test_transfer_to_unknown_user_returns_404(client):
    a = new_user(client)
    fund(client, a, 1000)

    assert send(client, a, 9999, 100).status_code == 404
    assert balance(client, a) == 1000


# ---------- idempotency ----------

def test_retry_with_same_key_returns_original_and_moves_money_once(client):
    a = new_user(client)
    b = new_user(client)
    fund(client, a, 10000)

    first = send(client, a, b, 500, key="retry-1")
    second = send(client, a, b, 500, key="retry-1")

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["transaction_id"] == first.json()["transaction_id"]
    assert balance(client, a) == 9500
    assert balance(client, b) == 500
    assert history(client, a).json()["total"] == 1


def test_same_key_with_different_amount_is_rejected(client):
    a = new_user(client)
    b = new_user(client)
    fund(client, a, 10000)

    assert send(client, a, b, 500, key="k-1").status_code == 201
    r = send(client, a, b, 900, key="k-1")

    assert r.status_code == 422
    assert balance(client, a) == 9500


# ---------- rate limiting ----------

def test_sixth_transfer_in_a_minute_is_blocked(client):
    a = new_user(client)
    b = new_user(client)
    fund(client, a, 10000)

    for i in range(5):
        assert send(client, a, b, 100, key=f"r-{i}").status_code == 201

    blocked = send(client, a, b, 100, key="r-6")

    assert blocked.status_code == 429
    assert "retry-after" in blocked.headers
    assert balance(client, a) == 9500  # the blocked transfer moved nothing


def test_replaying_a_key_is_not_rate_limited(client):
    a = new_user(client)
    b = new_user(client)
    fund(client, a, 10000)

    for i in range(5):
        send(client, a, b, 100, key=f"r-{i}")

    replay = send(client, a, b, 100, key="r-0")

    assert replay.status_code == 200


# ---------- history ----------

def test_history_pagination_direction_and_min_amount_filters(client):
    a = new_user(client, "A")
    b = new_user(client, "B")
    fund(client, a, 100000)
    fund(client, b, 100000)

    for amount in (100, 200, 300):
        assert send(client, a, b, amount).status_code == 201
    for amount in (400, 500, 600):
        assert send(client, b, a, amount).status_code == 201

    page1 = history(client, a, "?limit=4&page=1").json()
    page2 = history(client, a, "?limit=4&page=2").json()
    assert page1["total"] == 6
    assert len(page1["transactions"]) == 4
    assert len(page2["transactions"]) == 2

    ids = [t["id"] for t in page1["transactions"]]
    assert ids == sorted(ids, reverse=True)  # newest first

    assert history(client, a, "?direction=sent").json()["total"] == 3
    assert history(client, a, "?direction=received").json()["total"] == 3
    assert history(client, a, "?min_amount=300").json()["total"] == 4


def test_history_rejects_bad_filters(client):
    a = new_user(client)

    assert history(client, a, "?direction=abc").status_code == 400
    assert history(client, a, "?limit=100").status_code == 422
    assert history(client, 9999).status_code == 404


# ---------- concurrency ----------

def test_simultaneous_transfers_cannot_spend_the_same_money_twice(client):
    sender = new_user(client, "Sender")
    receiver = new_user(client, "Receiver")
    fund(client, sender, 1000)

    codes = []
    barrier = threading.Barrier(4)  # all 4 threads start at the same moment

    def attempt():
        own_client = TestClient(main.app)
        barrier.wait()
        codes.append(send(own_client, sender, receiver, 800).status_code)

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(codes) == 4
    assert codes.count(201) == 1
    assert balance(client, sender) == 200
    assert balance(client, receiver) == 800
    assert history(client, sender).json()["total"] == 1