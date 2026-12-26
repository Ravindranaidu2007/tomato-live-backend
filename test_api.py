from contextlib import closing
import unittest, time, sqlite3, json
from concurrent.futures import ThreadPoolExecutor
from simulate import server, auth, near, signed


class Contract(unittest.TestCase):
    def setUp(self):
        self.c, env = self.enterContext(server())
        self.path = env["DB_PATH"]
        actors = self.c.post(
            "/api/eval/actors",
            json=dict(
                near=near, riders=3, customers=2, restaurants=1, rider_capacity=1
            ),
        ).json()
        self.a, self.b, self.far = actors["riders"]
        self.user, self.other = actors["customers"]
        self.rest = actors["restaurants"][0]
        self.body = dict(
            restaurant_id=self.rest["id"],
            total=100,
            delivery_location=dict(lat=17.41, lng=78.4),
        )

    def create(self, key="a", total=100):
        return self.c.post(
            "/api/orders",
            json=self.body | dict(total=total),
            headers=auth(self.user) | {"Idempotency-Key": key},
        )

    def status(self, oid, status, actor=None):
        return self.c.post(
            f"/api/orders/{oid}/status",
            json=dict(status=status),
            headers=auth(actor or self.rest),
        )

    def ready(self, key="a"):
        oid = self.create(key).json()["id"]
        self.c.post("/api/payments/webhook", **signed(oid)).raise_for_status()
        for s in ["ACCEPTED", "READY"]:
            self.status(oid, s).raise_for_status()
        return oid

    def ping(self, a, lat=17.4):
        self.c.post(
            f"/api/riders/{a['id']}/location",
            headers=auth(a),
            json=near | dict(lat=lat),
        ).raise_for_status()

    def pending(self, a):
        return self.c.get(f"/api/riders/{a['id']}/offers", headers=auth(a)).json()[
            "offers"
        ]

    def wait_offer(self, a):
        for _ in range(70):
            f = self.pending(a)
            if f:
                return f[0]
            time.sleep(0.05)
        self.fail("No offer")

    def accept(self, a, f):
        return self.c.post(
            f"/api/riders/{a['id']}/offers/{f['offer_id']}/accept", headers=auth(a)
        )

    def test_creation_race(self):
        with ThreadPoolExecutor(12) as pool:
            ids = list(pool.map(lambda _: self.create().json()["id"], range(24)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(self.create(total=120).status_code, 409)
        self.assertEqual(self.c.get("/api/orders/" + ids[0]).status_code, 401)
        self.assertEqual(
            self.c.post(
                "/api/orders", json=self.body, headers=auth(self.user)
            ).status_code,
            422,
        )

    def test_payment_and_states(self):
        oid = self.create().json()["id"]
        self.assertEqual(self.status(oid, "ACCEPTED").status_code, 409)
        hook = "/api/payments/webhook"
        args = signed(oid)
        for bad, code in [
            (args | dict(content=args["content"] + b" "), 401),
            (signed(oid, ts=1), 401),
            (signed(oid, 99), 422),
        ]:
            self.assertEqual(self.c.post(hook, **bad).status_code, code)
        self.c.post(hook, **args).raise_for_status()
        self.assertEqual(self.c.post(hook, **args).status_code, 409)
        self.assertEqual(self.status(oid, "READY").status_code, 409)
        self.assertEqual(self.status(oid, "ACCEPTED", self.user).status_code, 403)
        self.status(oid, "CANCELLED", self.user).raise_for_status()
        self.assertEqual(self.status(oid, "ACCEPTED").status_code, 409)

    def test_capacity_and_accept_race(self):
        self.ping(self.a)
        with ThreadPoolExecutor(10) as pool:
            ids = set(pool.map(self.ready, map(str, range(10))))
            f = self.wait_offer(self.a)
            responses = list(
                pool.map(lambda _: self.accept(self.a, f).status_code, range(15))
            )
        self.assertEqual(responses.count(200), 1)
        self.assertEqual(responses.count(409), 14)
        self.assertEqual(self.pending(self.a), [])
        self.assertIn(f["order_id"], ids)
        self.status(f["order_id"], "CANCELLED", self.user).raise_for_status()
        self.assertNotEqual(self.wait_offer(self.a)["order_id"], f["order_id"])

    def test_nearest_timeout_and_offline(self):
        self.ping(self.a)
        self.ping(self.b, 17.402)
        self.ping(self.far, 19)
        oid = self.ready()
        f = self.wait_offer(self.a)
        self.assertEqual(self.accept(self.b, f).status_code, 404)
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("update offers set expires=expires-31")
            c.execute("update jobs set due=due-31")
        self.assertEqual(self.accept(self.a, f).status_code, 409)
        next_offer = self.wait_offer(self.b)
        self.assertEqual(next_offer["order_id"], oid)
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("update actors set seen=seen-61 where id=?", (self.b["id"],))
        self.assertEqual(self.accept(self.b, next_offer).status_code, 409)
        self.assertFalse(self.pending(self.far))

    def test_tracking_support(self):
        self.ping(self.a)
        oid = self.ready()
        self.accept(self.a, self.wait_offer(self.a)).raise_for_status()
        path = "/api/orders/" + oid + "/track"
        self.assertEqual(self.c.get(path, headers=auth(self.other)).status_code, 403)

        def ask(a):
            return self.c.post(
                "/api/support/ask",
                headers=auth(a),
                json=dict(order_id=oid, question="Why is it late?"),
            )

        self.assertEqual(ask(self.other).status_code, 403)
        self.assertEqual(ask(self.user).json()["delay_reason"], "AWAITING_PICKUP")
        with self.c.stream("GET", path, headers=auth(self.user)) as res:
            events = (
                json.loads(s[6:]) for s in res.iter_lines() if s.startswith("data: ")
            )
            first = next(events)
            self.status(oid, "PICKED_UP", self.a).raise_for_status()
            self.ping(self.a, 17.409)
            update = next(events)
            self.assertLess(update["eta_seconds"], first["eta_seconds"])
            self.assertEqual(self.status(oid, "CANCELLED", self.user).status_code, 409)
            self.status(oid, "DELIVERED", self.a).raise_for_status()
            self.assertEqual(next(events)["status"], "DELIVERED")
        self.assertEqual(ask(self.user).json()["status"], "DELIVERED")
        for _ in range(30):
            last = ask(self.user)
        self.assertEqual(last.status_code, 429)
