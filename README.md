# Tomato Live

Live: https://tomato-live-backend-jdo0.onrender.com (API docs at /docs)

A single-host delivery API with a persistent dispatch queue, signed mock payments, private live tracking and local support. Python 3.12, FastAPI, SQLite with R*Tree, PyJWT. No external AI key or database service needed.

## Try it on Windows

Clone the repo and open the folder in VS Code. In PowerShell run these commands from the folder containing api.py. Use Python 3.12 with SQLite R*Tree enabled.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe demo.py
.\.venv\Scripts\python.exe start.py
```

Open http://127.0.0.1:8000/docs for Swagger and /openapi.json for the schema. Ctrl+C stops the server. On Linux or macOS use python3.12 -m venv .venv followed by .venv/bin/python in place of the Windows executable. The local launcher generates a fresh JWT signing key each start unless supplied. The database persists, so old tokens become invalid when the key changes.

## Verify with real HTTP

Use the virtual environment's Python for these commands. Each starts its own server with a temporary database and isolated secrets. Run from the project root without Python optimization flags.

```sh
python demo.py
python demo.py --timeout
python -m unittest -v
python simulate.py
python simulate.py 300
```

The timeout demo waits 30.2 seconds, checks the old offer returns 409 and has rider two accept. Tests also advance database timestamps to cover expiry and offline checks quickly. The simulator creates 100 capacity-two riders, pings every five seconds during work, creates paid orders concurrently and drains offers with pickup and delivery. It checks order identity, observed capacity and uniqueness. This is a loopback benchmark with synthetic traffic. It does not establish public endpoint throughput.

## API recipe

All paths below start with /api. Use JSON and Authorization: Bearer TOKEN for the required actor. In Swagger click Authorize and paste just the token. Replace placeholders with returned IDs. These are the conventions implemented here.

1. POST /eval/actors without authentication using `{"riders":2,"restaurants":1,"customers":1,"near":{"lat":17.4,"lng":78.4},"rider_capacity":2}`. Returned arrays contain id and token, plus capacity for riders. Restaurant and customer coordinates start at near. Riders become available on first ping.
2. As each rider POST /riders/{id}/location with `{"lat":17.401,"lng":78.4}` every five seconds. Server receipt time determines freshness.
3. As customer POST /orders with header Idempotency-Key set to a fresh string and body `{"restaurant_id":"REPLACE","total":25000,"delivery_location":{"lat":17.42,"lng":78.4}}`. Use integer minor units throughout. Optional items contain name, price and quantity. Their sum must agree with total if both supplied. Without a destination the seeded customer point is used. Reusing the same customer/key and normalized body returns the same order with current state. Changed body returns 409.
4. POST /payments/webhook without JWT. Example body `{"id":"evt-1","type":"payment.succeeded","data":{"order_id":"REPLACE","amount":25000}}`. Sign the exact bytes sent. For a running local evaluation server use the following Python snippet with the order ID filled in.

```python
import httpx, simulate
simulate.secret = "whsec_aiopen_r2_test"
request = simulate.signed("REPLACE", 25000)
print(httpx.post("http://127.0.0.1:8000/api/payments/webhook", **request).json())
```

The X-Signature header is t=UNIX_SECONDS,v1=HEX where HEX is HMAC-SHA256 over timestamp, a dot and raw body bytes. The permitted time difference is 300 seconds. Wrong amount returns 422. Duplicate event or paid order returns 409 without applying payment twice. Successful payment leaves the order PLACED until restaurant acceptance.

5. As restaurant POST /orders/{id}/status with `{"status":"ACCEPTED"}`, then READY. Only the owning restaurant can advance these stages apart from admin. Customer or restaurant may cancel through READY with CANCELLED. Cancellation closes pending work and frees capacity. No refunds are simulated.
6. As rider GET /riders/{id}/offers. POST /riders/{id}/offers/{offerId}/accept with no body. Acceptance assigns the rider and leaves the order READY. Only the assigned rider or admin can advance to PICKED_UP and then DELIVERED through the status endpoint.
7. As owner GET /orders/{id}. For SSE use `curl -N -H "Authorization: Bearer TOKEN" http://127.0.0.1:8000/api/orders/ID/track`. Each data frame is a full JSON snapshot. It starts immediately, polls for changes every 500 ms and closes on a terminal status or token expiry. Reconnect for current state. Intermediate changes between polls may coalesce. ETA in seconds uses straight-line distance at 20 km/h, with the restaurant leg and 120 seconds for pickup before collection. Stale or unassigned positions yield null ETA. Delivery gives zero.
8. As customer POST /support/ask with `{"order_id":"REPLACE","question":"Why is it late?"}`. A small local multinomial Naive Bayes classifier picks delay or tracking intent. The order and delay tools read real status, assignment and freshness. Fixed rendering prevents fabricated explanations. delay_reason describes the observable stage for operations. No traffic data, promised time or external LLM is assumed.

Errors use `{"error":{"code":409,"message":"Payment required"}}`. Per-process sliding limits allow 30 support requests per customer and 60 seed calls per client IP each minute. Overflow returns 429. This is the rate limiting bonus. There is no route optimization or surge pricing.

## Walkthrough and trade-offs

- READY and the jobs row commit together. A separate thread polls durable jobs every 100 ms. A crash before commit rolls back. Pending and expired work is recovered on restart. Unmatched jobs retry after one second.
- The worker filters a bounding box using R*Tree, checks exact great-circle distance and ranks fresh candidates within RADIUS_KM (default 5). A rider silent for 60 seconds is ineligible. Each ping overwrites one position and index entry. An existing accepted assignment stays assigned during signal loss.
- SQLite BEGIN IMMEDIATE serializes writers before reading capacity. Active orders plus unexpired offers consume slots. The partial unique index allows only one open or accepted offer per order. Acceptance checks the deadline after taking the lock, conditionally assigns an unassigned READY order and removes the job atomically. Expired offers return 409 even before cleanup. The worker tries fresh untried riders first, then least recently offered candidates.
- This design targets a single city on one persistent host. SQLite has one writer, and polling costs grow with viewer count. For larger deployments evaluate a shared transactional store with spatial indexing, row locks, a durable queue and push fan-out. Measure before scaling.

## Deploy for evaluation

Use the Dockerfile on one always-on service. Mount persistent writable storage at /data for the tomato user, expose the host-provided PORT, enable HTTPS, disable proxy buffering for SSE and check /docs. Set JWT_SECRET to a private random value of at least 32 characters, ENABLE_EVAL=true and WEBHOOK_SECRET=whsec_aiopen_r2_test as specified. Generate a JWT secret with `python -c "import secrets; print(secrets.token_hex(32))"`. For local Docker Compose set JWT_SECRET in the shell and run `docker compose up --build`. Compose binds to loopback.

The test secret is public and evaluation seeding issues tokens. Use synthetic data only. For real use disable seeding, replace the webhook key, add trusted account provisioning and server-side menu pricing. Actor JWTs last 24 hours. A trusted operator with the same server environment can mint an admin token locally via `python -c "from api import token; print(token('operator','admin'))"`. Never publish tokens, database files or real secrets.

## Environment example

Set these in the host's settings before starting Uvicorn. Replace both placeholders. The public evaluation webhook value appears above. Keep the JWT key private and stable. The app reads process variables directly.

```dotenv
JWT_SECRET=<generate-a-random-private-key>
WEBHOOK_SECRET=<evaluation-value-or-private-provider-key>
ENABLE_EVAL=true
DB_PATH=/data/tomato.db
RADIUS_KM=5
PORT=8000
```

## Test logins and feature status

Use POST /api/eval/actors as shown above to obtain temporary customer, restaurant and rider credentials. Switch tokens using Swagger's Authorize button. There are no shared passwords. Admin issuance requires server access.

| Feature | Implementation |
|---|---|
| Auth and lifecycle | JWT, ownership checks, payment gate, cancellation and idempotency |
| Locations and dispatch | R*Tree, persistent jobs, reservations, timeout and reassignment |
| Tracking | SSE snapshots and distance-based ETA |
| Payments | Mock signed webhook with event deduplication |
| Support | Local intent model, order lookup and delay classification |
| Extras | Integration tests, moving riders and rate limits on two endpoints |
| Remaining | Route optimization, surge-aware assignment and public load verification |

See [Architecture](ARCHITECTURE.md) for the schema, diagram and design decisions.

## AI usage log

- 21 Dec 2026 — ChatGPT/Codex generated the initial backend, database design, tests, simulator, configuration and documentation. The initial commits are attributed to Codex.
- 24 Dec — The participant ran the Windows demo and tests. Windows reported a locked temporary SQLite file. ChatGPT suggested explicitly closing the test connections and supplied a revised simulator with graceful shutdown and bounded cleanup retries. The participant applied the fixes and reran the checks.
- Local evidence — Five integration tests passed. The Windows simulator recorded 300 unique deliveries with 100 riders in 30.70 seconds, with no observed duplicate assignments or capacity violations. Public infrastructure and evaluator tests may perform differently.
- 26 Dec — ChatGPT helped with Git setup and prepared the architecture and submission documentation. No external AI service is involved in dispatch, payment verification or order state decisions.
