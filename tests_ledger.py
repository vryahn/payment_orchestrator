"""Assert-based checks for ledger.py's outbox pattern. No framework -- run
directly:
    .venv/bin/python tests_ledger.py

Every test gets its own tempfile database -- never the repo's ledger.db.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import json
import os
import sqlite3
import sys
import tempfile

import ledger
import worker

FAILS, RUN = [], []


def check(name, cond):
    print(f"[{'PASS' if cond else 'FAIL'}] {name}")
    RUN.append(name)
    if not cond:
        FAILS.append(name)


def raises(exc, fn):
    try:
        fn()
    except exc:
        return True
    except Exception:
        return False
    return False


def _tmp_db():
    d = tempfile.mkdtemp()
    return os.path.join(d, "ledger.db")


def test_atomicity():
    db = _tmp_db()
    ledger._connect(db).close()  # create the schema, then attach a forced failure
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TRIGGER force_outbox_fail BEFORE INSERT ON outbox "
        "BEGIN SELECT RAISE(ABORT, 'forced failure for the atomicity test'); END;")
    conn.close()

    txn, decision = {"amount": 100, "gateway": "checkout"}, {"route_psp": "psp-a"}
    check("forced outbox failure raises",
          raises(sqlite3.DatabaseError,
                 lambda: ledger.record_decision(txn, decision, "atomic-key", db_path=db)))

    conn = sqlite3.connect(db)
    n_attempts = conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
    n_outbox = conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
    conn.close()
    check("no orphaned attempts row after rollback", n_attempts == 0)
    check("no orphaned outbox row after rollback", n_outbox == 0)


def test_idempotency():
    db = _tmp_db()
    txn = {"amount": 250, "gateway": "checkout"}
    first = {"route_psp": "psp-b"}
    d1 = ledger.record_decision(txn, first, "idem-key", db_path=db)
    d2 = ledger.record_decision(txn, {"route_psp": "psp-c"}, "idem-key", db_path=db)
    check("replay with the same key returns the original decision", d1 == first and d2 == first)

    check("changed intent is rejected without altering the original",
          raises(ValueError, lambda: ledger.record_decision(
              {**txn, "amount": 251}, first, "idem-key", db_path=db)))
    conn = sqlite3.connect(db)
    n_attempts = conn.execute(
        "SELECT COUNT(*) FROM attempts WHERE idempotency_key = ?", ("idem-key",)).fetchone()[0]
    n_outbox = conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
    conn.close()
    check("exactly one attempt row for the key", n_attempts == 1)
    check("exactly one outbox event for the key", n_outbox == 1)


def test_crash_mid_drain():
    db = _tmp_db()
    ledger.record_decision({"amount": 300, "gateway": "pos"}, {"route_psp": "psp-a"},
                           "crash-key", db_path=db)

    sink = []

    def crash_after_publish(event):
        sink.append(event)
        raise RuntimeError("simulated crash: publish succeeded, process died before the UPDATE")

    check("drain propagates a mid-loop publish failure",
          raises(RuntimeError, lambda: ledger.drain(crash_after_publish, db_path=db)))

    conn = sqlite3.connect(db)
    published_at = conn.execute("SELECT published_at FROM outbox").fetchone()[0]
    conn.close()
    check("event is still marked unpublished after the crash", published_at is None)

    n = ledger.drain(lambda event: sink.append(event), db_path=db)
    check("re-drain republishes the same event", n == 1 and len(sink) == 2)

    deduped = {event["id"]: event for event in sink}
    check("dedup by event id collapses the redelivery to one logical delivery", len(deduped) == 1)


def test_durability():
    db = _tmp_db()
    ledger.record_decision({"amount": 500, "gateway": "checkout"}, {"route_psp": "psp-a"},
                           "durable-key", db_path=db)

    # A fresh connection stands in for the process restarting: nothing here
    # reuses the connection record_decision() opened and closed above.
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT published_at FROM outbox").fetchone()
    conn.close()
    check("unpublished row survives closing and reopening the database",
          row is not None and row[0] is None)


def test_sink_recovery():
    db = _tmp_db()
    path = os.path.join(os.path.dirname(db), "events.jsonl")
    ledger.record_decision({"amount": 100}, {"route_psp": "psp-a"}, "one", db_path=db)
    both = Barrier(2)
    def drain_worker():
        sink = worker.jsonl_sink(path)
        def publish(event):
            both.wait(timeout=5)
            sink(event)
        return ledger.drain(publish, db_path=db)
    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = [pool.submit(drain_worker) for _ in range(2)]
        check("one successful mark across two concurrent drains", sum(r.result() for r in runs) == 1)
    ledger.record_decision({"amount": 101}, {"route_psp": "psp-b"}, "two", db_path=db)
    check("backlog reports the pending event", ledger.pending_stats(db)["pending"] == 1)
    with open(path, "ab") as f:
        f.write(b'{"id":2')
    check("fresh publisher recovers an interrupted append",
          ledger.drain(worker.jsonl_sink(path), db_path=db) == 1)
    with open(path) as f:
        check("durable event ids appear once", [json.loads(line)["id"] for line in f] == [1, 2])
    check("queue drained", ledger.pending_stats(db) == {"pending": 0, "oldest_seconds": 0})


def main():
    test_atomicity()
    test_idempotency()
    test_crash_mid_drain()
    test_durability()
    test_sink_recovery()
    db = _tmp_db()
    review = {"route_psp": None, "next_action": {"kind": "review", "psp": None, "reason": "Unknown"}}
    ledger.record_decision({"amount": 100}, review, "unresolved", db_path=db)
    with sqlite3.connect(db) as conn:
        check("a review is persisted as a recommendation",
              conn.execute("SELECT state FROM attempts").fetchone()[0] == "recommended_review")
        check("a review does not emit a routed event",
              conn.execute("SELECT event_type FROM outbox").fetchone()[0] == "decision.recommended")

    print(f"\n{len(RUN)} checks: {len(FAILS)} failed")
    if FAILS:
        print("FAILED:", FAILS)
        sys.exit(1)
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()
