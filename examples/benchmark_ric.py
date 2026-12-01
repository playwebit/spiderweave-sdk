"""
Benchmarks of RICCommit generation and verification (paper Tables 4, 5 and 6).

  Table 4  latency versus closure size |RIC|   (in-memory, and PostgreSQL end-to-end)
  Table 5  throughput and memory versus number of events (7-row closure)
  Table 6  chain verification latency versus chain depth

All figures use the released SDK. "In-memory" is protocol computation only
(no I/O); "PG" is end-to-end against PostgreSQL: INSERT of the closure rows
(write), SELECT of the closure (fetch) and the hash computation.

    export SW_PG="postgresql+psycopg2://postgres:pw@localhost/swbench"
    python examples/benchmark_ric.py --out benchmark_results.json
    python examples/benchmark_ric.py --quick --out /tmp/quick.json     # smoke test
"""
import argparse, json, math, os, platform, statistics, time, tracemalloc
import sqlalchemy as sa
import spiderweave
from spiderweave import (DependencySpec, ForeignKey, InMemoryRowSource, SQLRowSource, ric_commit)
from spiderweave.adapters.base_adapter import BaseDBAdapter
from spiderweave.chain_sequencer import ChainSequencer

ap = argparse.ArgumentParser()
ap.add_argument("--db", default=os.environ.get("SW_PG"))
ap.add_argument("--iters", type=int, default=30)
ap.add_argument("--warmup", type=int, default=5)
ap.add_argument("--quick", action="store_true")
ap.add_argument("--out", default="benchmark_results.json")
a = ap.parse_args()
Q = a.quick
SIZES = [2, 3, 5, 7, 10, 15, 20]
EVENTS = [100, 500] if Q else [100, 500, 1000, 5000, 10000]
DEPTHS = [1, 10, 50] if Q else [1, 10, 50, 100, 500, 1000]
ITERS = 5 if Q else a.iters
WARM = 1 if Q else a.warmup
eng = sa.create_engine(a.db, pool_size=5)
T = sa.text
TCRIT = {29: 2.045, 9: 2.262, 4: 2.776}          # two-sided 95% Student-t critical values


def stats(xs_ms):
    n = len(xs_ms); xs = sorted(xs_ms)
    sd = statistics.stdev(xs) if n > 1 else 0.0
    tc = TCRIT.get(n - 1, 2.0)
    return {"mean": statistics.mean(xs), "median": statistics.median(xs),
            "p95": xs[min(n - 1, math.ceil(0.95 * n) - 1)], "p99": xs[min(n - 1, math.ceil(0.99 * n) - 1)],
            "std": sd, "ci95": tc * sd / math.sqrt(n), "n": n}


def timed(fn, iters=ITERS, warm=WARM):
    for _ in range(warm):
        fn()
    out = []
    for _ in range(iters):
        t0 = time.perf_counter_ns(); fn(); out.append((time.perf_counter_ns() - t0) / 1e6)
    return out


def chain_spec(n):
    """n tables t1..tn; every row references the row of the next table (|RIC| = n)."""
    return DependencySpec({f"t{i}": "id" for i in range(1, n + 1)},
                          [ForeignKey(f"t{i}", "ref", f"t{i + 1}") for i in range(1, n)])


def mem_tables(n, key=1):
    return {f"t{i}": {key: {"id": key, "ref": key, "payload": "x" * 24, "n": i}} for i in range(1, n + 1)}


def create_pg(max_n=20):
    with eng.begin() as c:
        for i in range(1, max_n + 1):
            c.execute(T(f"drop table if exists t{i} cascade"))
        for i in range(max_n, 0, -1):
            c.execute(T(f"create table t{i}(id int primary key, ref int, payload text, n int)"))


class TimedSQLSource(SQLRowSource):
    """SQLRowSource that accumulates the time spent in SELECTs."""
    fetch_ns = 0
    def fetch(self, ident):
        t0 = time.perf_counter_ns(); r = super().fetch(ident); self.fetch_ns += time.perf_counter_ns() - t0; return r


R = {"environment": {"sdk_version": spiderweave.__version__, "python": platform.python_version(), "sqlalchemy": sa.__version__,
                     "os": platform.platform(), "cpu_count": os.cpu_count(), "iterations": ITERS, "warmup": WARM, "quick": Q}}
with eng.connect() as c:
    R["environment"]["postgresql"] = c.execute(T("select version()")).scalar().split(",")[0]

# ── Table 4 ───────────────────────────────────────────────────────────────────
create_pg()
t4 = []
for n in SIZES:
    spec, src = chain_spec(n), InMemoryRowSource(mem_tables(n))
    anchors = [("t1", 1)]
    commit = ric_commit(anchors, spec, src, 1000).commit
    gen = timed(lambda: ric_commit(anchors, spec, src, 1000))
    ver = timed(lambda: ric_commit(anchors, spec, src, 1000).commit == commit)
    # PostgreSQL end-to-end: write n rows, read the closure, hash
    pg_total, pg_write, pg_fetch = [], [], []
    for it in range(ITERS + WARM):
        with eng.begin() as c:
            for i in range(1, n + 1):
                c.execute(T(f"delete from t{i}"))
        t0 = time.perf_counter_ns()
        with eng.begin() as c:
            for i in range(1, n + 1):
                c.execute(T(f"insert into t{i}(id, ref, payload, n) values (1, 1, :p, :n)"), {"p": "x" * 24, "n": i})
        t1 = time.perf_counter_ns()
        s = TimedSQLSource(eng, spec)
        with s:
            ric_commit(anchors, spec, s, 1000)
        t2 = time.perf_counter_ns()
        if it >= WARM:
            pg_write.append((t1 - t0) / 1e6); pg_fetch.append(s.fetch_ns / 1e6); pg_total.append((t2 - t0) / 1e6)
    t4.append({"closure_size": n, "gen": stats(gen), "ver": stats(ver), "pg_total": stats(pg_total),
               "pg_write": stats(pg_write), "pg_fetch": stats(pg_fetch)})
    print(f"[T4] |RIC|={n:<3} gen {t4[-1]['gen']['mean']:.4f} ms  ver {t4[-1]['ver']['mean']:.4f} ms  PG total {t4[-1]['pg_total']['mean']:.3f} ms")
R["table4"] = t4

# ── Table 5 ───────────────────────────────────────────────────────────────────
t5 = []
spec7 = chain_spec(7)
for E in EVENTS:
    anchors = [("t1", 1)]
    tracemalloc.start(); t0 = time.perf_counter()
    for e in range(E):
        ric_commit(anchors, spec7, InMemoryRowSource(mem_tables(7)), 1000 + e)
    im_s = time.perf_counter() - t0; peak = tracemalloc.get_traced_memory()[1] / 1e6; tracemalloc.stop()
    # tracemalloc above includes building the per-event rows; measure the commit alone for the time figure
    srcs = InMemoryRowSource(mem_tables(7)); t0 = time.perf_counter()
    for e in range(E):
        ric_commit(anchors, spec7, srcs, 1000 + e)
    im_s = time.perf_counter() - t0
    with eng.begin() as c:
        for i in range(1, 8): c.execute(T(f"delete from t{i}"))
    wr = fe = 0.0; t0 = time.perf_counter()
    for e in range(E):
        w0 = time.perf_counter()
        with eng.begin() as c:
            for i in range(1, 8):
                c.execute(T(f"insert into t{i}(id, ref, payload, n) values (:k, :k, :p, :n)"), {"k": e + 1, "p": "x" * 24, "n": i})
        w1 = time.perf_counter()
        s = TimedSQLSource(eng, spec7)
        with s:
            ric_commit([("t1", e + 1)], spec7, s, 1000 + e)
        wr += w1 - w0; fe += s.fetch_ns / 1e9
    pg_s = time.perf_counter() - t0
    t5.append({"events": E, "im_total_s": im_s, "im_events_per_s": E / im_s, "im_ms_per_event": 1000 * im_s / E, "im_peak_mem_mb": peak,
               "pg_total_s": pg_s, "pg_events_per_s": E / pg_s, "pg_ms_per_event": 1000 * pg_s / E,
               "pg_write_ms": 1000 * wr / E, "pg_fetch_ms": 1000 * fe / E})
    print(f"[T5] events={E:<6} in-memory {t5[-1]['im_events_per_s']:,.0f} ev/s   PG {t5[-1]['pg_ms_per_event']:.3f} ms/ev")
R["table5"] = t5

# ── Table 6 ───────────────────────────────────────────────────────────────────
class MemDB(BaseDBAdapter):
    def __init__(self): self.events = []
    def get_row_hash(self, t, r): return "0" * 64
    def get_table_chain(self, t, r): return []
    def get_chain_history(self, chain_id, before_timestamp=None, limit=50):
        ev = [e for e in self.events if e["chain_id"] == chain_id and (before_timestamp is None or e["timestamp"] < before_timestamp)]
        ev.sort(key=lambda e: e["timestamp"], reverse=True); return ev[:limit]
    def save_chain_event(self, e): self.events.append(dict(e))
    def get_rows_for_event(self, cfg, ctx): return {}

t6 = []
for d in DEPTHS:
    db = MemDB(); seq = ChainSequencer(db)
    for k in range(d):
        seq.sequence_event("c", "%064x" % (k + 1), "update", {}, 1000 + 10 * k)
    assert seq.verify_chain_integrity("c")["valid"]
    xs = timed(lambda: seq.verify_chain_integrity("c"), iters=10, warm=2)
    t6.append({"depth": d, **stats(xs)})
    print(f"[T6] depth={d:<5} mean {t6[-1]['mean']:.3f} ms")
R["table6"] = t6

with open(a.out, "w") as f:
    json.dump(R, f, indent=2)
print("wrote", a.out)
