"""Run a complete, isolated HTTP example. Use --timeout to let the first offer expire."""

import sys, time
from simulate import auth, near, server, signed


def main(c):
    def post(path, actor, body, **headers):
        return (
            c.post("/api/" + path, json=body, headers=auth(actor) | headers)
            .raise_for_status()
            .json()
        )

    actors = (
        c.post(
            "/api/eval/actors",
            json=dict(near=near, riders=2, customers=1, restaurants=1),
        )
        .raise_for_status()
        .json()
    )
    customer = actors["customers"][0]
    rest = actors["restaurants"][0]
    a, b = actors["riders"]
    for i, r in enumerate((a, b)):
        post(f"riders/{r['id']}/location", r, dict(lat=17.4 + i * 0.001, lng=78.4))
    order = post(
        "orders",
        customer,
        dict(
            restaurant_id=rest["id"],
            total=25000,
            delivery_location=dict(lat=17.42, lng=78.4),
        ),
        **{"Idempotency-Key": "example-1"},
    )
    oid = order["id"]
    print(order)
    c.post("/api/payments/webhook", **signed(oid, 25000)).raise_for_status()

    def change(actor, state):
        print(post(f"orders/{oid}/status", actor, dict(status=state))["status"])

    change(rest, "ACCEPTED")
    change(rest, "READY")

    def offer(r):
        for _ in range(30):
            path = f"riders/{r['id']}/offers"
            fs = (
                c.get("/api/" + path, headers=auth(r))
                .raise_for_status()
                .json()["offers"]
            )
            if fs:
                return path + "/" + fs[0]["offer_id"] + "/accept"
            time.sleep(0.1)
        raise RuntimeError("Offer not received")

    rider = a
    path = offer(a)
    if "--timeout" in sys.argv:
        time.sleep(30.2)
        assert c.post("/api/" + path, headers=auth(a)).status_code == 409
        print("First offer expired. Next rider gets the order.")
        rider = b
        path = offer(b)
    post(path, rider, {})
    change(rider, "PICKED_UP")
    print(
        post(
            "support/ask", customer, dict(order_id=oid, question="Where is my order?")
        )["answer"]
    )
    change(rider, "DELIVERED")


if __name__ == "__main__":
    with server() as (c, _):
        main(c)
