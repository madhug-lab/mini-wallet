import uuid
import requests

URL = "http://127.0.0.1:8000/transfer"

for i in range(1, 8):
    body = {"from_user_id": 1, "to_user_id": 2, "amount": 100}
    headers = {"Idempotency-Key": str(uuid.uuid4())}
    r = requests.post(URL, json=body, headers=headers)
    print(i, r.status_code, r.headers.get("retry-after"))