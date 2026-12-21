"""Local intent classification. Only the read tools supply facts to the renderer."""

import math
import re
import time
from collections import Counter


def words(s):
    return re.findall("[a-z]+", s.lower())


training = {
    "delay": "why is my order late delay delayed taking so long still waiting slow what is the reason for delay why late",
    "location": "where is my order where is the rider status track order when will it arrive location eta delivery update",
}
counts = {k: Counter(words(s)) for k, s in training.items()}
vocab = set().union(*counts.values())


def classify(question):
    def score(k):
        c = counts[k]
        return sum(
            math.log((1 + c[w]) / (len(vocab) + c.total()))
            for w in words(question)
            if w in vocab
        )

    return max(counts, key=score)


def delay_tool(o):
    s = o["status"]
    if s in ("DELIVERED", "CANCELLED"):
        return "CLOSED", "The order is closed."
    if not o["paid"]:
        return "PAYMENT_PENDING", "Payment has not been confirmed."
    if s == "PLACED":
        return "AWAITING_RESTAURANT", "The restaurant has not accepted yet."
    if s == "ACCEPTED":
        return "PREPARATION", "The restaurant has not marked it ready."
    if not o["rider_id"]:
        return "AWAITING_RIDER", "No rider has accepted yet."
    if not o["rider_online"]:
        return "STALE_LOCATION", "The rider location is out of date."
    if s == "READY":
        return "AWAITING_PICKUP", "Pickup has not been recorded."
    return "IN_TRANSIT", "No specific cause of delay is recorded."


def respond(question, order_tool):
    intent = classify(question)
    o = order_tool()
    reason, note = delay_tool(o)
    text = f"Order {o['id']} is {o['status']}. {note}"
    if o["rider_location"]:
        p = o["rider_location"]
        text += f" Last rider position ({p['lat']:.5f}, {p['lng']:.5f}). Estimated arrival in {math.ceil(o['eta_seconds'] / 60)} min."
    if intent == "delay" and reason != "CLOSED":
        text += f" In this stage for {max(0, int(time.time() - o['changed']))} seconds. No promised time is recorded, so lateness is unconfirmed."
    return dict(
        answer=text,
        intent=intent,
        status=o["status"],
        delay_reason=reason,
        eta_seconds=o["eta_seconds"],
        order_id=o["id"],
    )
