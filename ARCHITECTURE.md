# Tomato Live architecture

One FastAPI process serves HTTP and SSE. Its lifespan starts a dispatch thread. Both use a shared SQLite file in WAL mode with a separate connection per transaction.

```mermaid
flowchart TD
    C[Customer] -->|Order or question| A[FastAPI]
    R[Restaurant] -->|Status| A
    D[Rider] -->|Position and offers| A
    P[Mock payment provider] -->|Signed event| A
    A -->|Transactional writes| DB[(SQLite)]
    DB -->|Due jobs| W[Dispatch thread]
    W -->|Reserve or requeue| DB
    DB -->|Authorized snapshot| S[SSE and support tools]
    S -->|Status and ETA| C
```

## Data model

| Table | Identity and relationship | Stored facts |
|---|---|---|
| actors | Integer n plus unique external id | Role, capacity, coordinates and last server receipt time |
| geo | R*Tree keyed by actors.n | Latest rider point as a bounding box |
| orders | id, customer and restaurant references, optional rider reference | Status, payment flag, integer total, destination, request body, timestamps and customer-scoped idempotency key |
| payments | Event id and unique order reference | Successful mock payment receipt |
| jobs | One row per queued order | Next dispatch or expiry time |
| offers | Offer id with rider and order references | State and expiration. A partial unique index permits only one open or accepted offer per order |

## Critical paths

1. Order creation compares the normalized request on a customer/key retry. The payment handler verifies the timestamp and HMAC over the raw body, then records the event and paid flag atomically. The restaurant must accept before marking READY.
2. READY and queue insertion commit together. The worker selects due jobs, filters nearby riders using the spatial index and checks exact distance. Riders silent for 60 seconds are excluded. Previously untried riders get priority during reassignment.
3. An unexpired reservation consumes capacity alongside READY and PICKED_UP assignments. BEGIN IMMEDIATE acquires the write lock before counting. Acceptance checks ownership, expiry, freshness and capacity before conditionally assigning the order, closing the offer and deleting its job in one transaction. A late request receives 409 even if the worker has yet to expire the offer.
4. An expired offer releases capacity after 30 seconds. Unmatched jobs retry after one second. Cancellation before pickup closes outstanding work. Delivery frees the slot. Committed jobs survive restarts on persistent storage.
5. The customer stream reads authorized snapshots every half second. ETA uses the pickup leg before collection, then the delivery leg. The support classifier routes questions to an order snapshot and delay_tool. Rendered answers use recorded facts only.

## Trade-offs and next steps

SQLite serializes writes, simplifying reservations but limiting write throughput. R*Tree bounds candidate searches and each ping replaces one position. No route history is stored. SSE polling can coalesce rapid updates and scales with connected viewers. Estimated travel times exclude traffic. Moving to multiple hosts would require shared transactional storage, coordinated worker claims, shared rate limits and event distribution. A candidate next step is PostgreSQL with PostGIS and a measured load comparison.
