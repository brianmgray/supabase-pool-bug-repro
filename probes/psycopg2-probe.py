"""
The same race, driven from Python instead of postgres.js.

The point of this one is the negative result. postgres.js sends named prepared
statements by default; psycopg2 does not. If the ghost row depended on
SERIALIZABLE conflict handling alone, both drivers should show it. Only the
prepared-statement path does, which is what moves suspicion onto the pooler's
extended-protocol handling rather than onto SSI timing.

It also records pg_backend_pid() and txid_current() at both ends of each
transaction, to test whether a transaction is being split across server
backends. Note that the extra round-trips this needs are themselves enough to
stop the bug reproducing on the postgres.js path, so a null result here says
less than it looks.

    pip install psycopg2-binary
    TRANSACTION_POOL_URL=... SESSION_POOL_URL=... python probes/psycopg2-probe.py

Needs the `credits` table from schema.sql, same as repro.js.
"""

from __future__ import annotations

import os
import sys
import threading
import uuid

import psycopg2

TRANSACTION_URL = os.environ.get("TRANSACTION_POOL_URL")
SESSION_URL = os.environ.get("SESSION_POOL_URL")
CONCURRENCY = 8
HOLD = 10

if not TRANSACTION_URL or not SESSION_URL:
    sys.exit("Set TRANSACTION_POOL_URL and SESSION_POOL_URL (see .env.example).")

results: list[dict] = []
lock = threading.Lock()


def worker(i: int, customer: str) -> None:
    key = f"hold-{i}-{uuid.uuid4()}"
    rec: dict = {"i": i, "key": key}
    try:
        con = psycopg2.connect(TRANSACTION_URL, connect_timeout=20)
        con.autocommit = False
        cur = con.cursor()
        cur.execute("set transaction isolation level serializable")

        cur.execute("select pg_backend_pid(), txid_current()")
        rec["pid_start"], rec["txid_start"] = cur.fetchone()

        cur.execute("select coalesce(sum(amount),0)::int from credits where customer_id = %s",
                    (customer,))
        if cur.fetchone()[0] < HOLD:
            raise RuntimeError("insufficient")

        cur.execute(
            """insert into credits (customer_id, amount, type, idempotency_key)
               values (%s, %s, 'HELD', %s)
               on conflict (idempotency_key) do nothing returning id""",
            (customer, -HOLD, key))
        row = cur.fetchone()
        rec["returned"] = row[0] if row else None

        cur.execute("select pg_backend_pid(), txid_current()")
        rec["pid_end"], rec["txid_end"] = cur.fetchone()

        con.commit()
        rec["commit"] = "ok"
        con.close()
    except Exception as exc:  # noqa: BLE001 - classify rather than swallow
        code = getattr(exc, "pgcode", None)
        rec["commit"] = f"{code or type(exc).__name__}"
    with lock:
        results.append(rec)


def main() -> None:
    customer = f"probe-{uuid.uuid4()}"

    seed = psycopg2.connect(SESSION_URL, connect_timeout=20)
    seed.autocommit = True
    seed.cursor().execute(
        "insert into credits (customer_id, amount, type, idempotency_key) values (%s, 100, 'GRANT', %s)",
        (customer, f"grant-{uuid.uuid4()}"))
    seed.close()

    threads = [threading.Thread(target=worker, args=(i, customer)) for i in range(CONCURRENCY)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Verified on a connection that had nothing to do with the writes.
    con = psycopg2.connect(SESSION_URL, connect_timeout=20)
    cur = con.cursor()
    cur.execute("select idempotency_key from credits where customer_id = %s", (customer,))
    persisted = {r[0] for r in cur.fetchall()}
    con.close()

    print(f"{'#':<3}{'commit':<14}{'returned':<10}{'pid start':<11}{'pid end':<11}persisted")
    ghosts = moved = 0
    for r in sorted(results, key=lambda x: x["i"]):
        ok = r["key"] in persisted
        if r.get("commit") == "ok" and r.get("returned") is not None and not ok:
            ghosts += 1
        shifted = r.get("pid_start") and r.get("pid_end") and r["pid_start"] != r["pid_end"]
        if shifted:
            moved += 1
        print(f"{r['i']:<3}{str(r.get('commit')):<14}{str(r.get('returned')):<10}"
              f"{str(r.get('pid_start')):<11}{str(r.get('pid_end')):<11}"
              f"{'yes' if ok else 'NO'}{'   <-- PID CHANGED' if shifted else ''}")

    print(f"\nghost rows: {ghosts}")
    print(f"transactions whose backend PID changed mid-transaction: {moved}")


if __name__ == "__main__":
    main()
