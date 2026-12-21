import logging
import math
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager

DB = os.getenv("DB_PATH", "data.db")
RADIUS = float(os.getenv("RADIUS_KM", "5"))


def uid():
    return uuid.uuid4().hex


@contextmanager
def db(write=False):
    c = sqlite3.connect(DB, timeout=10, isolation_level=None)
    c.row_factory = sqlite3.Row
    try:
        c.execute("pragma foreign_keys=ON")
        c.execute("begin immediate" if write else "begin")
        yield c
        c.commit()
    finally:
        c.close()


def setup():
    with db() as c:
        c.commit()
        c.execute("pragma journal_mode=WAL")
        c.executescript("""
  create table if not exists actors(
   n integer primary key,id text unique,role text,capacity integer,lat real,lng real,seen real);
  create virtual table if not exists geo using rtree(n,minlat,maxlat,minlng,maxlng);
  create table if not exists orders(
   id text primary key,customer_id text references actors(id),restaurant_id text references actors(id),
   rider_id text references actors(id),status text,total integer,paid integer default 0,
   lat real,lng real,idem text,body text,created real,changed real,unique(customer_id,idem));
  create index if not exists carrying on orders(rider_id,status);
  create table if not exists payments(id text primary key,order_id text unique references orders(id));
  create table if not exists jobs(order_id text primary key references orders(id),due real);
  create index if not exists due on jobs(due);
  create table if not exists offers(offer_id text primary key,order_id text references orders(id),
   rider_id text references actors(id),expires real,state text);
  create unique index if not exists single_offer on offers(order_id) where state in ('open','accepted');
  create index if not exists history on offers(order_id,expires);
  create index if not exists reserved on offers(rider_id,state,expires);
  """)


def km(a, b, x, y):
    h = (
        math.sin(math.radians(a - x) / 2) ** 2
        + math.cos(math.radians(a))
        * math.cos(math.radians(x))
        * math.sin(math.radians(b - y) / 2) ** 2
    )
    return 12742 * math.asin(math.sqrt(min(1, h)))


def load(c, r, now):
    return c.execute(
        """select
 (select count(*) from orders where rider_id=? and status in ('READY','PICKED_UP'))+
 (select count(*) from offers where rider_id=? and state='open' and expires>?)""",
        (r, r, now),
    ).fetchone()[0]


def dispatch(c, oid, now):
    p = c.execute(
        "select a.* from actors a join orders o on a.id=o.restaurant_id where o.id=?",
        (oid,),
    ).fetchone()
    c.execute(
        "update offers set state='expired' where order_id=? and state='open' and expires<=?",
        (oid, now),
    )
    a, b = p["lat"], p["lng"]
    dy = RADIUS / 110
    dx = dy / max(1e-9, math.cos(math.radians(min(90, abs(a) + dy))))
    if abs(b) + dx >= 180:
        dx = 360
    riders = c.execute(
        """select a.* from geo g join actors a using(n)
 where g.maxlat>=? and g.minlat<=? and g.maxlng>=? and g.minlng<=? and seen>?""",
        (a - dy, a + dy, b - dx, b + dx, now - 60),
    )
    # Rotate through previous candidates before retrying the same rider.
    tried = {
        s[0]: s[1]
        for s in c.execute(
            "select rider_id,max(expires) from offers where order_id=? group by rider_id",
            (oid,),
        )
    }
    ranked = sorted(
        (tried.get(r["id"], 0), km(a, b, r["lat"], r["lng"]), r["id"], r["capacity"])
        for r in riders
    )
    due = now + 1
    for _, distance, r, capacity in ranked:
        if distance <= RADIUS and load(c, r, now) < capacity:
            due = now + 30
            c.execute("insert into offers values(?,?,?,?,'open')", (uid(), oid, r, due))
            break
    c.execute("update jobs set due=? where order_id=?", (due, oid))


def worker(stop):
    while not stop.is_set():
        try:
            with db() as c:
                ready = c.execute(
                    "select 1 from jobs where due<=? limit 1", (time.time(),)
                ).fetchone()
            if not ready:
                stop.wait(0.1)
                continue
            with db(True) as c:
                for row in c.execute(
                    "select order_id from jobs where due<=? order by due limit 8",
                    (time.time(),),
                ).fetchall():
                    dispatch(c, row[0], time.time())
        except Exception:
            logging.exception("Dispatch failed, retrying")
            stop.wait(0.5)
