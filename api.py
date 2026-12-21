import asyncio
import hmac
import json
import os
import re
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import jwt
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPBearer
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException as HTTPError

from store import db, km, load, setup, uid, worker
from support import respond

SECRET = os.environ["JWT_SECRET"]
HOOK = os.environ["WEBHOOK_SECRET"]
if len(SECRET) < 32 or not HOOK:
    raise ValueError("Set a long JWT_SECRET and WEBHOOK_SECRET")


@asynccontextmanager
async def lifespan(app):
    setup()
    stop = threading.Event()
    t = threading.Thread(target=worker, args=(stop,), daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join()


app = FastAPI(title="Tomato Live", version="1.0", lifespan=lifespan)


def error(code, msg):
    return JSONResponse({"error": {"code": code, "message": msg}}, status_code=code)


@app.exception_handler(HTTPError)
async def http_error(req, e):
    return error(e.status_code, e.detail)


@app.exception_handler(RequestValidationError)
async def invalid(req, e):
    x = e.errors()[0]
    return error(422, ".".join(map(str, x["loc"])) + " " + x["msg"])


@app.exception_handler(Exception)
async def unexpected(req, e):
    return error(500, "Internal error")


def check(condition, msg="Conflict", code=409):
    if not condition:
        raise HTTPException(code, msg)


def token(id, role):
    return jwt.encode(
        dict(sub=id, role=role, exp=int(time.time()) + 86400), SECRET, algorithm="HS256"
    )


def auth(credentials=Depends(HTTPBearer(auto_error=False))):
    check(credentials, "Bearer token required", 401)
    try:
        p = jwt.decode(
            credentials.credentials,
            SECRET,
            algorithms=["HS256"],
            options={"require": ["exp", "sub", "role"]},
        )
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid or expired token")
    return p


User = Annotated[dict, Depends(auth)]


def allow(u, role, id=None):
    check(
        u["role"] == "admin" or (u["role"] == role and (id is None or u["sub"] == id)),
        "Forbidden",
        403,
    )


class Model(BaseModel):
    model_config = ConfigDict(
        extra="forbid", allow_inf_nan=False, populate_by_name=True
    )


class Point(Model):
    lat: float = Field(ge=-90, le=90, strict=True)
    lng: float = Field(ge=-180, le=180, strict=True)


Count = Annotated[int, Field(ge=0, le=1000, strict=True)]


class Actors(Model):
    riders: Count = 0
    restaurants: Count = 0
    customers: Count = 0
    near: Point
    rider_capacity: int = Field(default=2, ge=1, le=50, strict=True)


class Item(Model):
    name: str = Field(min_length=1, max_length=150)
    quantity: int = Field(
        gt=0, le=1000, strict=True, validation_alias=AliasChoices("quantity", "qty")
    )
    price: int = Field(
        gt=0,
        le=10**9,
        strict=True,
        validation_alias=AliasChoices("price", "unit_price"),
    )


class Order(Model):
    restaurant_id: str = Field(min_length=1, max_length=128)
    customer_id: str | None = None
    total: int | None = Field(
        default=None,
        gt=0,
        le=10**12,
        strict=True,
        validation_alias=AliasChoices("total", "amount"),
    )
    delivery_location: Point | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "delivery_location", "dropoff", "delivery", "dropoff_location"
        ),
    )
    items: list[Item] = Field(default_factory=list, max_length=100)


class Change(Model):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class Payment(Model):
    order_id: str
    amount: int = Field(gt=0, strict=True)


class Event(Model):
    id: str = Field(min_length=1, max_length=200)
    type: Literal["payment.succeeded"]
    data: Payment


class Question(Model):
    order_id: str
    question: str = Field(
        min_length=1,
        max_length=500,
        validation_alias=AliasChoices("question", "message"),
    )


buckets = {}
lock = threading.Lock()


def limit(key, count):
    with lock:
        now = time.monotonic()
        if len(buckets) > 4096:
            for k in list(buckets):
                if buckets[k][-1] <= now - 60:
                    del buckets[k]
        q = buckets.setdefault(key, deque())
        while q and q[0] <= now - 60:
            q.popleft()
        check(len(q) < count, "Rate limit exceeded", 429)
        q.append(now)


@app.get("/")
def home():
    return {"service": "Tomato Live", "docs": "/docs"}


@app.post("/api/eval/actors")
def actors(x: Actors, request: Request):
    check(os.getenv("ENABLE_EVAL", "").lower() in ("true", "1"), "Disabled", 404)
    limit(("seed", request.client.host), 60)
    out = {}
    with db(True) as c:
        for role in ["rider", "customer", "restaurant"]:
            group = out[role + "s"] = []
            for _ in range(getattr(x, role + "s")):
                id = uid()
                c.execute(
                    "insert into actors(id,role,capacity,lat,lng) values(?,?,?,?,?)",
                    (id, role, x.rider_capacity, x.near.lat, x.near.lng),
                )
                record = dict(id=id, token=token(id, role))
                if role == "rider":
                    record["capacity"] = x.rider_capacity
                group.append(record)
    return out


def find(c, id, u=None):
    o = c.execute("select * from orders where id=?", (id,)).fetchone()
    check(o, "Order not found", 404)
    if u and u["role"] != "admin":
        check(
            u["role"] in ("customer", "rider", "restaurant")
            and u["sub"] == o[u["role"] + "_id"],
            "Forbidden",
            403,
        )
    return o


def public(o):
    return {
        k: o[k]
        for k in (
            "id",
            "status",
            "total",
            "customer_id",
            "restaurant_id",
            "rider_id",
            "paid",
            "created",
            "changed",
        )
    } | {"paid": bool(o["paid"])}


@app.post("/api/orders", status_code=201)
def create(
    x: Order,
    u: User,
    key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)],
):
    allow(u, "customer")
    customer = x.customer_id or u["sub"]
    allow(u, "customer", customer)
    check(key.strip(), "Empty key", 422)
    subtotal = sum(i.quantity * i.price for i in x.items)
    total = x.total or subtotal
    check(
        0 < total <= 10**12 and (not subtotal or subtotal == total),
        "Missing or inconsistent total",
        422,
    )
    body = x.model_dump_json()
    with db(True) as c:
        old = c.execute(
            "select * from orders where customer_id=? and idem=?", (customer, key)
        ).fetchone()
        if old:
            check(old["body"] == body, "Key reused with different request")
            return public(old)
        check(
            c.execute(
                "select 1 from actors where id=? and role='restaurant'",
                (x.restaurant_id,),
            ).fetchone(),
            "Restaurant not found",
            404,
        )
        p = c.execute(
            "select * from actors where id=? and role='customer'", (customer,)
        ).fetchone()
        check(p, "Customer not found", 404)
        dest = x.delivery_location or Point(lat=p["lat"], lng=p["lng"])
        id = uid()
        now = time.time()
        c.execute(
            """insert into orders(id,customer_id,restaurant_id,status,total,lat,lng,idem,body,created,changed)
   values(?,?,?,'PLACED',?,?,?,?,?,?,?)""",
            (
                id,
                customer,
                x.restaurant_id,
                total,
                dest.lat,
                dest.lng,
                key,
                body,
                now,
                now,
            ),
        )
        return public(find(c, id))


@app.post(
    "/api/payments/webhook",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["id", "type", "data"],
                        "properties": {
                            "id": {"type": "string"},
                            "type": {"const": "payment.succeeded"},
                            "data": Payment.model_json_schema(),
                        },
                    }
                }
            },
        }
    },
)
async def webhook(
    request: Request, signature: Annotated[str, Header(alias="X-Signature")]
):
    raw = await request.body()
    m = re.fullmatch(r"t=(\d{1,12}),\s*v1=([a-fA-F0-9]{64})", signature)
    check(m and abs(time.time() - int(m[1])) <= 300, "Invalid or stale signature", 401)
    expected = hmac.digest(HOOK.encode(), m[1].encode() + b"." + raw, "sha256").hex()
    check(hmac.compare_digest(expected, m[2].lower()), "Invalid signature", 401)
    try:
        e = Event.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(422, "Invalid payment")
    return await asyncio.to_thread(pay, e)


def pay(e):
    with db(True) as c:
        o = find(c, e.data.order_id)
        check(
            not o["paid"]
            and o["status"] == "PLACED"
            and not c.execute("select 1 from payments where id=?", (e.id,)).fetchone(),
            "Payment replay or closed order",
        )
        check(e.data.amount == o["total"], "Incorrect amount", 422)
        c.execute("insert into payments values(?,?)", (e.id, o["id"]))
        c.execute("update orders set paid=1 where id=?", (o["id"],))
        return public(find(c, o["id"]))


@app.post("/api/orders/{id}/status")
def change(id: str, x: Change, u: User):
    with db(True) as c:
        o = find(c, id, u)
        s = x.status
        if s == "CANCELLED":
            check(u["role"] != "rider", "Forbidden", 403)
            check(
                o["status"] in ("PLACED", "ACCEPTED", "READY"),
                "Cannot cancel after pickup",
            )
            c.execute("delete from jobs where order_id=?", (id,))
            c.execute(
                "update offers set state='cancelled' where order_id=? and state in ('open','accepted')",
                (id,),
            )
            c.execute("update orders set rider_id=null where id=?", (id,))
        else:
            if s in ("ACCEPTED", "READY"):
                allow(u, "restaurant", o["restaurant_id"])
            else:
                check(o["rider_id"], "No assigned rider")
                allow(u, "rider", o["rider_id"])
            check(o["paid"], "Payment required")
            check(
                {
                    "PLACED": "ACCEPTED",
                    "ACCEPTED": "READY",
                    "READY": "PICKED_UP",
                    "PICKED_UP": "DELIVERED",
                }.get(o["status"])
                == s,
                "Illegal transition",
            )
        now = time.time()
        c.execute("update orders set status=?,changed=? where id=?", (s, now, id))
        if s == "READY":
            c.execute("insert into jobs values(?,?)", (id, now))
        return public(find(c, id))


@app.post("/api/riders/{id}/location")
def ping(id: str, x: Point, u: User):
    allow(u, "rider", id)
    with db(True) as c:
        now = time.time()
        row = c.execute(
            "update actors set lat=?,lng=?,seen=? where id=? and role='rider' returning n",
            (x.lat, x.lng, now, id),
        ).fetchone()
        check(row, "Unknown rider", 404)
        c.execute(
            "insert or replace into geo values(?,?,?,?,?)",
            (row[0], x.lat, x.lat, x.lng, x.lng),
        )
        return dict(online=True, updated_at=now)


@app.get("/api/riders/{id}/offers")
def offers(id: str, u: User):
    allow(u, "rider", id)
    with db() as c:
        now = time.time()
        return {
            "offers": [
                dict(r)
                for r in c.execute(
                    """select offer_id,order_id from offers join actors on rider_id=actors.id
  where rider_id=? and state='open' and expires>? and seen>?""",
                    (id, now, now - 60),
                )
            ]
        }


@app.post("/api/riders/{id}/offers/{offerId}/accept")
def accept(id: str, offerId: str, u: User):
    allow(u, "rider", id)
    with db(True) as c:
        now = time.time()
        f = c.execute(
            "select * from offers where offer_id=? and rider_id=?", (offerId, id)
        ).fetchone()
        check(f, "Offer not found", 404)
        check(f["state"] == "open" and f["expires"] > now, "Offer closed or expired")
        r = c.execute("select * from actors where id=?", (id,)).fetchone()
        check(
            r["seen"] > now - 60 and load(c, id, now) <= r["capacity"],
            "Rider unavailable",
        )
        oid = f["order_id"]
        check(
            c.execute(
                "update orders set rider_id=? where id=? and status='READY' and rider_id is null",
                (id, oid),
            ).rowcount,
            "Already assigned",
        )
        c.execute("update offers set state='accepted' where offer_id=?", (offerId,))
        c.execute("delete from jobs where order_id=?", (oid,))
        return public(find(c, oid))


def snapshot(id, u):
    with db() as c:
        o = find(c, id, u)
        result = public(o) | dict(
            rider_location=None, eta_seconds=None, rider_online=False
        )
        if o["status"] == "DELIVERED":
            result["eta_seconds"] = 0
        if not o["rider_id"] or o["status"] not in ("READY", "PICKED_UP"):
            return result
        r = c.execute("select * from actors where id=?", (o["rider_id"],)).fetchone()
        if r["seen"] <= time.time() - 60:
            return result
        result.update(
            rider_location=dict(lat=r["lat"], lng=r["lng"], updated_at=r["seen"]),
            rider_online=True,
        )
        a, b = r["lat"], r["lng"]
        distance = 0
        if o["status"] == "READY":
            p = c.execute(
                "select * from actors where id=?", (o["restaurant_id"],)
            ).fetchone()
            distance = km(a, b, p["lat"], p["lng"])
            a, b = p["lat"], p["lng"]
        distance += km(a, b, o["lat"], o["lng"])
        result["eta_seconds"] = round(distance * 180) + (
            120 if o["status"] == "READY" else 0
        )
        return result


@app.get("/api/orders/{id}")
def get_order(id: str, u: User):
    return snapshot(id, u)


@app.get(
    "/api/orders/{id}/track",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def track(id: str, u: User):
    allow(u, "customer")
    first = await asyncio.to_thread(snapshot, id, u)

    async def stream():
        previous = None
        current = first
        last = 0
        while time.time() < u["exp"]:
            if current != previous:
                yield "data: " + json.dumps(current) + "\n\n"
                previous = current
                last = time.time()
            elif time.time() - last > 12:
                yield ": heartbeat\n\n"
                last = time.time()
            if current["status"] in ("CANCELLED", "DELIVERED"):
                return
            await asyncio.sleep(0.5)
            current = await asyncio.to_thread(snapshot, id, u)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/support/ask")
def ask(x: Question, u: User):
    allow(u, "customer")
    limit(("ask", u["sub"]), 30)
    return respond(x.question, lambda: snapshot(x.order_id, u))
