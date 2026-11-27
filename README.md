# Mini Wallet

A small payments wallet built to practice the problems real payment systems deal with: correctness, retries, and concurrency. Users sign up, add money, send money to each other, and see their transaction history.

Live demo: https://mini-wallet-6slz.onrender.com
(Free hosting: the first load after idle takes about a minute, and the demo database resets whenever the app restarts.)

## What it does

- Sign up, add money, and send money to another user by user id
- Transactions list with filters (sent, received, minimum amount) and pagination
- Safe retries: pressing Send twice or retrying after a network error never pays twice
- Rate limiting on transfers: at most 5 per minute per sender
- Plain HTML and JavaScript frontend that talks to the API with `fetch`

## Stack

- Backend: Python, FastAPI, SQLAlchemy
- Database: SQLite (the connection string in `database.py` can point to MySQL)
- Frontend: HTML, CSS, and JavaScript, served by FastAPI
- Tests: pytest

## Architecture

```mermaid
flowchart LR
  B["Browser: index.html + fetch"] -->|JSON over HTTP| A["FastAPI app: main.py"]
  A --> D[("SQLite via SQLAlchemy")]
  A --> R["In-memory rate limiter"]
```

Tables: `users` (balance), `transactions` (one row per transfer), `idempotency_keys` (saved result for each payment attempt).

## API

| Method | Path | What it does |
|---|---|---|
| POST | `/signup` | Create a user |
| GET | `/users/{id}` | Get a user and balance |
| POST | `/users/{id}/deposit` | Add money |
| POST | `/transfer` | Send money. Requires an `Idempotency-Key` header |
| GET | `/users/{id}/transactions` | History. Query: `page`, `limit`, `direction`, `min_amount` |

Interactive docs are at `/docs` when the server is running.

## Design decisions

**Money is stored as whole paise, never decimals.** Floats give rounding errors (0.1 + 0.2 is not exactly 0.3). The frontend converts rupees to paise once, at the edge.

**Transfers are atomic.** The debit, the credit, the transaction record, and the idempotency key are saved in one database commit. If anything fails, everything rolls back, so money never leaves one account without arriving in the other.

**Idempotency keys.** The client sends a unique key for each payment attempt. The server saves the key and the original response in the same commit as the transfer. A retry with the same key returns the saved response (status 200) and moves nothing. The same key with a different amount is rejected with 422. The key column is unique, so two identical requests arriving at the same moment cannot both succeed.

**Rate limiting.** A sliding window allows 5 transfer attempts per sender per 60 seconds, and returns 429 with a `Retry-After` header. Replays of an already-processed key skip the limiter, so safe retries are not punished.

## Problems I hit

**1. Lost updates under concurrent transfers.** My first version read the sender's balance, subtracted in Python, and wrote the result back. I wrote a test that fired four simultaneous 800 transfers from an account holding 1000. All four returned 201, but the sender only lost 800, so the ledger and the balances disagreed. The fix was to stop doing read-modify-write in application code and let the database do the check and the debit in one statement: `UPDATE users SET balance = balance - ? WHERE id = ? AND balance >= ?`. If no row changes, the balance was too low. The same test now gives one 201 and three 400s, and it stays in the suite as a regression test.

**2. Wrong times in the history.** SQLite stores timestamps in UTC with no timezone label, so the page showed UTC. The frontend now marks the value as UTC and converts it to local time.

**3. My own test hid a bug.** The first race test only checked the total money, which stayed correct by luck. It now also compares the number of successful transfers with the money that actually moved.

## Known limitations

- On the free hosting plan the SQLite database is wiped when the service restarts, so demo data does not last. A production setup would use a managed database such as Postgres.
- The rate limiter keeps its counters in memory. They reset when the server restarts and would not be shared across several server copies. A real deployment would keep them in a shared store such as Redis.
- There is no login. Anyone who knows a user id can act as that user. This project focuses on the money logic, not authentication.
- SQLite locks the whole database on writes. For real concurrency I would move to MySQL or PostgreSQL with row-level locking.

## Run it locally

```
python -m venv venv
venv\Scripts\activate
pip install fastapi uvicorn sqlalchemy pytest httpx
uvicorn main:app --reload
```

Open http://127.0.0.1:8000/ for the app, or http://127.0.0.1:8000/docs for the API docs. On Mac or Linux, activate with `source venv/bin/activate`.

## Run the tests

```
pytest -v
```

The 14 tests use a temporary database, so `wallet.db` is never touched. They cover signup, deposits, transfers, idempotency, rate limiting, history filters, and a concurrency test with four simultaneous transfers.

The `scripts` folder has two demos that need the server running: `race_demo.py` and `rate_limit_demo.py`.

## Project layout

```
main.py        API routes and transfer logic
models.py      database tables
database.py    database connection
index.html     frontend
tests/         pytest tests
scripts/       manual demo scripts
```