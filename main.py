import hashlib
import json
import os
import threading
import time
from collections import defaultdict, deque
from typing import Optional

from fastapi import FastAPI, Depends, HTTPException, Query, Header, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import engine, get_db, Base
import models

Base.metadata.create_all(bind=engine)

app = FastAPI()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# rate limit: each sender can attempt at most 5 transfers per 60 seconds
RATE_LIMIT_MAX = 5
RATE_LIMIT_WINDOW = 60

_attempts = defaultdict(deque)  # user_id -> times of recent transfer attempts
_attempts_lock = threading.Lock()


class SignupIn(BaseModel):
    name: str
    email: str


class AmountIn(BaseModel):
    amount: int = Field(gt=0)  # must be greater than 0


class TransferIn(BaseModel):
    from_user_id: int
    to_user_id: int
    amount: int = Field(gt=0)


def user_to_dict(user):
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "balance": user.balance,
    }


def txn_to_dict(txn):
    return {
        "id": txn.id,
        "from_user_id": txn.from_user_id,
        "to_user_id": txn.to_user_id,
        "amount": txn.amount,
        "status": txn.status,
        "created_at": txn.created_at,
    }


def make_request_hash(data: TransferIn) -> str:
    raw = f"{data.from_user_id}:{data.to_user_id}:{data.amount}"
    return hashlib.sha256(raw.encode()).hexdigest()


def replay_saved_response(saved, request_hash, response: Response):
    # same key but a different request body means the client made a mistake
    if saved.request_hash != request_hash:
        raise HTTPException(
            status_code=422,
            detail="Idempotency key was already used with a different request",
        )
    response.status_code = 200  # 200 = replayed, 201 = newly created
    return json.loads(saved.response_json)


def check_rate_limit(user_id: int):
    now = time.time()
    with _attempts_lock:  # the lock stops two requests editing the list at once
        attempts = _attempts[user_id]

        # forget attempts that are older than the window
        while attempts and now - attempts[0] >= RATE_LIMIT_WINDOW:
            attempts.popleft()

        if len(attempts) >= RATE_LIMIT_MAX:
            retry_after = int(RATE_LIMIT_WINDOW - (now - attempts[0])) + 1
            raise HTTPException(
                status_code=429,
                detail="Too many transfers. Try again later.",
                headers={"Retry-After": str(retry_after)},
            )

        attempts.append(now)


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(os.path.join(BASE_DIR, "index.html"))


@app.post("/signup", status_code=201)
def signup(data: SignupIn, db: Session = Depends(get_db)):
    existing = db.query(models.User).filter(models.User.email == data.email).first()
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")

    user = models.User(name=data.name, email=data.email)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user_to_dict(user)


@app.get("/users/{user_id}")
def get_user(user_id: int, db: Session = Depends(get_db)):
    user = db.get(models.User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user_to_dict(user)


@app.post("/users/{user_id}/deposit")
def deposit(user_id: int, data: AmountIn, db: Session = Depends(get_db)):
    user = db.get(models.User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # let the database add the amount, so two deposits at once don't overwrite each other
    db.execute(
        update(models.User)
        .where(models.User.id == user_id)
        .values(balance=models.User.balance + data.amount)
    )
    db.commit()
    db.refresh(user)
    return user_to_dict(user)


@app.post("/transfer", status_code=201)
def transfer(
    data: TransferIn,
    response: Response,
    idempotency_key: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    if not idempotency_key:
        raise HTTPException(status_code=400, detail="Idempotency-Key header is required")

    if data.from_user_id == data.to_user_id:
        raise HTTPException(status_code=400, detail="Cannot transfer to yourself")

    sender = db.get(models.User, data.from_user_id)
    receiver = db.get(models.User, data.to_user_id)
    if not sender or not receiver:
        raise HTTPException(status_code=404, detail="User not found")

    request_hash = make_request_hash(data)

    # if this key was already processed, return the saved result and stop
    saved = (
        db.query(models.IdempotencyKey)
        .filter(models.IdempotencyKey.key == idempotency_key)
        .first()
    )
    if saved:
        return replay_saved_response(saved, request_hash, response)

    check_rate_limit(sender.id)

    try:
        # debit only if the balance is enough, as one atomic statement
        debit = db.execute(
            update(models.User)
            .where(
                models.User.id == sender.id,
                models.User.balance >= data.amount,
            )
            .values(balance=models.User.balance - data.amount)
        )
        if debit.rowcount == 0:
            raise HTTPException(status_code=400, detail="Insufficient balance")

        # credit the receiver, also done by the database
        db.execute(
            update(models.User)
            .where(models.User.id == receiver.id)
            .values(balance=models.User.balance + data.amount)
        )

        txn = models.Transaction(
            from_user_id=sender.id,
            to_user_id=receiver.id,
            amount=data.amount,
            status="success",
        )
        db.add(txn)
        db.flush()  # gives txn an id without committing yet

        # reload the real balances from the database
        db.refresh(sender)
        db.refresh(receiver)

        result = {
            "transaction_id": txn.id,
            "from_user_id": txn.from_user_id,
            "to_user_id": txn.to_user_id,
            "amount": txn.amount,
            "status": txn.status,
            "sender_balance": sender.balance,
            "receiver_balance": receiver.balance,
        }

        db.add(
            models.IdempotencyKey(
                key=idempotency_key,
                request_hash=request_hash,
                response_json=json.dumps(result),
            )
        )

        db.commit()  # debit, credit, record and key are saved together
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        # two requests with the same key arrived at the same moment
        # and the database's unique rule on "key" stopped the second one
        db.rollback()
        saved = (
            db.query(models.IdempotencyKey)
            .filter(models.IdempotencyKey.key == idempotency_key)
            .first()
        )
        if saved:
            return replay_saved_response(saved, request_hash, response)
        raise HTTPException(status_code=500, detail="Transfer failed")
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="Transfer failed")

    return result


@app.get("/users/{user_id}/transactions")
def transaction_history(
    user_id: int,
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=50),
    direction: Optional[str] = None,  # "sent" or "received"
    min_amount: Optional[int] = Query(None, ge=1),
    db: Session = Depends(get_db),
):
    user = db.get(models.User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if direction not in (None, "sent", "received"):
        raise HTTPException(status_code=400, detail="direction must be 'sent' or 'received'")

    query = db.query(models.Transaction)

    if direction == "sent":
        query = query.filter(models.Transaction.from_user_id == user_id)
    elif direction == "received":
        query = query.filter(models.Transaction.to_user_id == user_id)
    else:
        query = query.filter(
            or_(
                models.Transaction.from_user_id == user_id,
                models.Transaction.to_user_id == user_id,
            )
        )

    if min_amount is not None:
        query = query.filter(models.Transaction.amount >= min_amount)

    total = query.count()
    items = (
        query.order_by(models.Transaction.id.desc())  # newest first
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    return {
        "page": page,
        "limit": limit,
        "total": total,
        "transactions": [txn_to_dict(t) for t in items],
    }