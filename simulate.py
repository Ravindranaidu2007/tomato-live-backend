"""Run only against an isolated test database. Uses real HTTP and a fresh server."""

import asyncio, os, sys, time, json, hmac, uuid, tempfile, subprocess, socket, secrets
from contextlib import contextmanager
import httpx

secret = "local-simulator"
near = {"lat": 17.4, "lng": 78.4}


def serve_child(port):
    import threading
    import uvicorn

    app = uvicorn.Server(uvicorn.Config("api:app", host="127.0.0.1", port=port, access_log=False))

    def wait_for_parent():
        sys.stdin.buffer.read(1)
        app.should_exit = True

    threading.Thread(target=wait_for_parent, daemon=True).start()
    app.run()


@contextmanager
def temporary_database():
    directory = tempfile.TemporaryDirectory()
    try:
        yield directory.name
    finally:
        # Windows can briefly retain a file lock after the server exits.
        for attempt in range(11):
            try:
                directory.cleanup()
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) != 32 or attempt == 10:
                    raise
                time.sleep(0.1 * (attempt + 1))


@contextmanager
def server():
    with temporary_database() as folder:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        env = dict(
            os.environ,
            DB_PATH=folder + "/test.db",
            JWT_SECRET=secrets.token_hex(32),
            WEBHOOK_SECRET=secret,
            ENABLE_EVAL="true",
        )
        proc = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--serve", str(port)],
            stdin=subprocess.PIPE,
            env=env,
        )
        try:
            with httpx.Client(base_url=url, trust_env=False) as client:
                for _ in range(100):
                    try:
                        client.get("/openapi.json").raise_for_status()
                        break
                    except httpx.ConnectError:
                        time.sleep(0.05)
                else:
                    raise RuntimeError("Server unavailable")
                yield client, env
        finally:
            # EOF requests graceful shutdown, including the dispatch worker.
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise


def auth(a):
    return {"Authorization": "Bearer " + a["token"]}


def signed(oid, amount=100, ts=None):
    raw = json.dumps(
        dict(
            id=uuid.uuid4().hex,
            type="payment.succeeded",
            data=dict(order_id=oid, amount=amount),
        )
    ).encode()
    t = str(int(time.time()) if ts is None else ts)
    sig = hmac.digest(secret.encode(), t.encode() + b"." + raw, "sha256").hex()
    return dict(
        content=raw,
        headers={"X-Signature": f"t={t},v1={sig}", "Content-Type": "application/json"},
    )


async def run(url, n):
    start = time.monotonic()
    async with httpx.AsyncClient(
        base_url=url,
        timeout=20,
        trust_env=False,
        limits=httpx.Limits(max_connections=24, max_keepalive_connections=24),
    ) as c:

        async def post(path, actor=None, body=None, **kwargs):
            if actor:
                kwargs.update(
                    headers=auth(actor) | kwargs.get("headers", {}), json=body
                )
            resp = await c.post("/api/" + path, **kwargs)
            resp.raise_for_status()
            return resp.json()

        actors = await post(
            "eval/actors",
            json=dict(
                riders=100, customers=10, restaurants=1, near=near, rider_capacity=2
            ),
        )
        rest = actors["restaurants"][0]
        riders = actors["riders"]
        customers = actors["customers"]
        assigned = {}
        active = {a["id"]: set() for a in riders}
        deliveries = set()

        async def status(oid, actor, state):
            return await post(f"orders/{oid}/status", actor, dict(status=state))

        async def place(i):
            o = await post(
                "orders",
                customers[i % 10],
                dict(restaurant_id=rest["id"], total=100),
                headers={"Idempotency-Key": str(i)},
            )
            oid = o["id"]
            await post("payments/webhook", **signed(oid))
            await status(oid, rest, "ACCEPTED")
            await status(oid, rest, "READY")
            return oid

        async def move(step):
            await asyncio.gather(
                *(
                    post(
                        f"riders/{a['id']}/location",
                        a,
                        dict(lat=17.4 + i * 0.0001, lng=78.4 + step * 0.0001),
                    )
                    for i, a in enumerate(riders)
                )
            )

        async def drive(a):
            r = a["id"]
            path = f"riders/{r}/offers"
            res = await c.get("/api/" + path, headers=auth(a))
            res.raise_for_status()
            pending = res.json()["offers"]
            assert len(pending) + len(active[r]) <= 2
            for f in pending:
                o = await post(path + "/" + f["offer_id"] + "/accept", a, {})
                oid = o["id"]
                assert (
                    oid == f["order_id"] and oid not in assigned and o["rider_id"] == r
                )
                assigned[oid] = r
                active[r].add(oid)
            for oid in list(active[r]):
                await status(oid, a, "PICKED_UP")
                result = await status(oid, a, "DELIVERED")
                assert result["status"] == "DELIVERED"
                active[r].remove(oid)
                deliveries.add(oid)

        await move(0)

        async def movement():
            step = 1
            while True:
                await asyncio.sleep(5)
                await move(step)
                step += 1

        task = asyncio.create_task(movement())
        try:
            orders = await asyncio.gather(*(place(i) for i in range(n)))
            while len(deliveries) < n:
                assert time.monotonic() - start < 120, len(deliveries)
                await asyncio.gather(*(drive(a) for a in riders))
                await asyncio.sleep(0.15)
            assert set(orders) == deliveries and len(assigned) == n
            await move(10)
            print(
                f"100 riders, {n} unique deliveries, no duplicate assignments or observed capacity violations, {time.monotonic() - start:.2f}s"
            )
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    if sys.argv[1:2] == ["--serve"]:
        serve_child(int(sys.argv[2]))
        sys.exit(0)
    with server() as (client, _):
        asyncio.run(
            run(str(client.base_url), int(sys.argv[1]) if len(sys.argv) > 1 else 200)
        )
