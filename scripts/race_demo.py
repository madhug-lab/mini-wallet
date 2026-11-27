import threading
import uuid

import requests

BASE = "http://127.0.0.1:8000"


def make_user(name):
    email = f"{uuid.uuid4().hex[:8]}@test.com"
    r = requests.post(f"{BASE}/signup", json={"name": name, "email": email})
    return r.json()["id"]


sender = make_user("Sender")
receiver = make_user("Receiver")
requests.post(f"{BASE}/users/{sender}/deposit", json={"amount": 1000})

results = []
barrier = threading.Barrier(4)  # makes all 4 threads start together


def attempt():
    barrier.wait()
    r = requests.post(
        f"{BASE}/transfer",
        json={"from_user_id": sender, "to_user_id": receiver, "amount": 800},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    results.append(r.status_code)


threads = [threading.Thread(target=attempt) for _ in range(4)]
for t in threads:
    t.start()
for t in threads:
    t.join()

s = requests.get(f"{BASE}/users/{sender}").json()["balance"]
r = requests.get(f"{BASE}/users/{receiver}").json()["balance"]
successes = results.count(201)

print("status codes:", results)
print("sender balance:", s)
print("receiver balance:", r)
print("total money:", s + r, "(should be 1000)")
print("successful transfers:", successes, "-> money moved:", successes * 800)
print("money actually moved:", 1000 - s)
print("OK" if successes * 800 == 1000 - s == r and s >= 0 else "BUG: ledger and balances disagree")