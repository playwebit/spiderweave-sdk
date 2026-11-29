"""
Robustness evaluation of SpiderWeave v1.1 (Reviewer 1, points 7, 8 and 11).

Scenarios (n events each, seed 42, PostgreSQL):
  A  malicious modification of each table of the closure, row deletion
  B  structural cases: inserted child rows, deleted parent rows, changed and
     NULL foreign keys, cyclic references, schema evolution
  C  legitimate post-event updates (false positives)
  D  concurrent writers: REPEATABLE READ vs READ COMMITTED snapshot reads
  E  anchoring / recording failures and recovery
  F  stale blockchain observation (simulated node lag)
  G  chain-level tampering (deleted / modified / reordered chain events)

    export SW_PG="postgresql+psycopg2://postgres:pw@localhost/swrobust"
    python examples/robustness_eval.py --n 200 --out robustness_results.json

The database user must be allowed to SET session_replication_role (superuser),
which models an insider with privileged access who can bypass foreign keys.
"""
import argparse, json, os, platform, random, sys, threading, time
import sqlalchemy as sa
import spiderweave
from spiderweave import (SpiderWeave, DependencySpec, DeclaredEdge, SQLRowSource,
                         BlockchainAnchorError, ChainRecordError, TamperDetectedError)
from spiderweave.adapters.postgres_adapter import PostgresAdapter
from spiderweave.adapters.base_blockchain_adapter import BaseBlockchainAdapter

ap = argparse.ArgumentParser()
ap.add_argument("--n", type=int, default=200)
ap.add_argument("--seed", type=int, default=42)
ap.add_argument("--out", default="robustness_results.json")
ap.add_argument("--db", default=os.environ.get("SW_PG"))
a = ap.parse_args()
N, rng = a.n, random.Random(a.seed)
eng = sa.create_engine(a.db, pool_size=10, max_overflow=10)
T = sa.text
RESULTS = []


def rec(group, name, n, hits, expected, note=""):
    """hits = number of trials with the 'positive' outcome described by `name`."""
    RESULTS.append({"group": group, "scenario": name, "n": n, "count": hits,
                    "rate_pct": round(100.0 * hits / n, 1) if n else None,
                    "expected": expected, "note": note})
    print(f"[{group}] {name:<70} {hits:>4}/{n:<4} ({RESULTS[-1]['rate_pct']}%)  expected: {expected}")


# ── schema: a seven-table NFT marketplace closure + an unrelated history table ──
DDL = """
drop table if exists transactions, audit_log, listings, ownership, sessions, nfts, nft_metadata, wallets, spider_chain_events cascade;
create table wallets(address text primary key, public_key text, status text, ver int default 0, pinned_nft text);
create table nft_metadata(id int primary key, token_uri text, content_hash text);
create table nfts(token_id text primary key, creator text references wallets(address), owner text references wallets(address), metadata_id int references nft_metadata(id));
alter table wallets add constraint wallets_pinned_fk foreign key (pinned_nft) references nfts(token_id);
create table sessions(id int primary key, wallet text references wallets(address), token text, last_seen bigint, ver int default 0);
create table ownership(id int primary key, nft text references nfts(token_id), wallet text references wallets(address), since bigint);
create table listings(id int primary key, nft text references nfts(token_id), seller text references wallets(address), price int);
create table audit_log(id int primary key, nft text references nfts(token_id), action text);
create table transactions(id serial primary key, wallet text references wallets(address), amount int, created bigint);
create table spider_chain_events(chain_id text, spider_hash text, event_type text, timestamp bigint, metadata text);
create index on spider_chain_events(chain_id, timestamp);
"""


def reset():
    with eng.begin() as c:
        for stmt in [s for s in DDL.split(";\n") if s.strip()]:
            c.execute(T(stmt))


class Clock:
    t = 1_000_000
    @classmethod
    def next(cls):
        cls.t += 10
        return cls.t


def populate(i, cycle=False):
    """One mint event: nft + 2 wallets (no balance column) + metadata + 2 sessions + ownership + listing + 2 audit rows."""
    with eng.begin() as c:
        for w in (f"c{i}", f"o{i}"):
            c.execute(T("insert into wallets(address,public_key,status) values(:a,:k,'active')"),
                      {"a": w, "k": f"pk-{w}-{rng.getrandbits(32):08x}"})
        c.execute(T("insert into nft_metadata values(:i,:u,:h)"), {"i": i, "u": f"ipfs://m{i}", "h": f"{rng.getrandbits(64):016x}"})
        c.execute(T("insert into nfts values(:t,:c,:o,:m)"), {"t": f"T{i}", "c": f"c{i}", "o": f"o{i}", "m": i})
        c.execute(T("insert into sessions values(:i,:w,:t,:ls,0)"), {"i": 2 * i, "w": f"c{i}", "t": f"tok-c{i}", "ls": 1})
        c.execute(T("insert into sessions values(:i,:w,:t,:ls,0)"), {"i": 2 * i + 1, "w": f"o{i}", "t": f"tok-o{i}", "ls": 1})
        c.execute(T("insert into ownership values(:i,:t,:w,:s)"), {"i": i, "t": f"T{i}", "w": f"o{i}", "s": 5})
        c.execute(T("insert into listings values(:i,:t,:w,:p)"), {"i": i, "t": f"T{i}", "w": f"o{i}", "p": rng.randint(1, 1000)})
        for k in (0, 1):
            c.execute(T("insert into audit_log values(:i,:t,:a)"), {"i": 2 * i + k, "t": f"T{i}", "a": ("mint", "list")[k]})
        if cycle:
            c.execute(T("update wallets set pinned_nft=:t where address=:w"), {"t": f"T{i}", "w": f"c{i}"})


class MockChain(BaseBlockchainAdapter):
    """Adapter stub with fault injection and simulated node lag."""
    def __init__(self):
        self.txs, self.visible, self.fail, self.lag = {}, set(), False, False
    def anchor_hash(self, spider_hash, chain_id, event_type, metadata=None):
        if self.fail:
            raise ConnectionError("node unreachable")
        tx = "0x%064x" % (len(self.txs) + 1)
        self.txs[tx] = spider_hash
        if not self.lag:
            self.visible.add(tx)
        return tx
    def verify_on_chain(self, tx_hash):
        if tx_hash not in self.visible:
            return {"verified": False, "error": "transaction not found"}
        return {"verified": True, "spider_hash": self.txs[tx_hash], "block_number": 1, "timestamp": 0}
    def get_anchored_hashes(self, chain_id, limit=50):
        return []


class FlakyDB(PostgresAdapter):
    """PostgresAdapter whose k-th upcoming save_chain_event call fails."""
    fail_at = None
    def save_chain_event(self, event):
        if self.fail_at is not None:
            if self.fail_at == 0:
                self.fail_at = None
                raise RuntimeError("chain-history store unavailable")
            self.fail_at -= 1
        super().save_chain_event(event)


def reflect(**kw):
    return DependencySpec.from_sqlalchemy(
        eng, declared_edges=kw.pop("edges", FULL_EDGES), **kw)

FULL_EDGES = [DeclaredEdge.reverse_fk("wallets", "sessions", "wallet", "address"),
              DeclaredEdge.reverse_fk("nfts", "ownership", "nft", "token_id"),
              DeclaredEdge.reverse_fk("nfts", "listings", "nft", "token_id"),
              DeclaredEdge.reverse_fk("nfts", "audit_log", "nft", "token_id")]


def event(sc, i, spec):
    with SQLRowSource(eng, spec) as src:
        return sc.create_and_anchor_ric(f"T{i}", "mint", [("nfts", f"T{i}")], spec, src, timestamp=Clock.next())


def live(sc, i, spec, out):
    with SQLRowSource(eng, spec) as src:
        return sc.verify_ric_live(f"T{i}", [("nfts", f"T{i}")], spec, src, out["commit"], out["timestamp"],
                                  out["result"].member_hashes)


def fresh(db_cls=PostgresAdapter, edges=None, **specKw):
    reset()
    spec = reflect(edges=FULL_EDGES if edges is None else edges, **specKw)
    chain = MockChain()
    sc = SpiderWeave(db_cls(a.db), chain)
    return sc, spec, chain


def run_batch(sc, spec, n, cycle=False):
    outs = []
    for i in range(n):
        populate(i, cycle=cycle)
        outs.append(event(sc, i, spec))
    return outs


def sql(stmt, **p):
    with eng.begin() as c:
        c.execute(T("set local session_replication_role = replica"))   # insider bypasses FK triggers
        c.execute(T(stmt), p)


t_start = time.time()
with eng.connect() as c:
    pg_version = c.execute(T("select version()")).scalar()

# ════════════ A. malicious modification of every table of the closure ════════════
sc, spec, chain = fresh()
outs = run_batch(sc, spec, N)
sizes = {o["closure_size"] for o in outs}
tables_in_closure = {t for o in outs[:1] for (t, _) in o["members"]}
print("closure sizes:", sizes, "tables:", sorted(tables_in_closure))
attacks = {
    "NFT row (nfts.owner)":              lambda i: sql("update nfts set owner=creator where token_id=:t", t=f"T{i}"),
    "Wallet row (wallets.status)":       lambda i: sql("update wallets set status='frozen' where address=:w", w=f"c{i}"),
    "Session row (sessions.token)":      lambda i: sql("update sessions set token='stolen' where id=:i", i=2 * i),
    "Metadata row (nft_metadata.token_uri)": lambda i: sql("update nft_metadata set token_uri='ipfs://evil' where id=:i", i=i),
    "Ownership row (ownership.wallet)":  lambda i: sql("update ownership set wallet=:w where id=:i", w=f"c{i}", i=i),
    "Listing row (listings.price)":      lambda i: sql("update listings set price=price+1 where id=:i", i=i),
    "Audit row (audit_log.action)":      lambda i: sql("update audit_log set action='forged' where id=:i", i=2 * i),
    "Row deletion (audit_log row)":      lambda i: sql("delete from audit_log where id=:i", i=2 * i + 1),
}
for name, atk in attacks.items():
    hits = 0
    for i in range(N):
        atk(i)
        hits += live(sc, i, spec, outs[i])["tampered"]
        # the stored snapshot is untouched by the attack and still verifies against the anchored commit
    rec("A", f"Tamper: {name}", N, hits, "100% detected")
ctl_sc, ctl_spec, _c = fresh(); co = run_batch(ctl_sc, ctl_spec, N)
rec("A", "Control: no modification, live verification passes", N,
    sum(not live(ctl_sc, i, ctl_spec, co[i])["tampered"] for i in range(N)), "100% pass")

# ════════════ B. structural cases ════════════
def structural(name, mutate, edges, expect, cycle=False):
    sc, spec, _ = fresh(edges=edges)
    outs = run_batch(sc, spec, N, cycle=cycle)
    hits = 0
    for i in range(N):
        mutate(i)
        hits += live(sc, i, spec, outs[i])["tampered"]
    rec("B", name, N, hits, expect)

structural("Inserted child session of the creator wallet (reverse edge declared)",
           lambda i: sql("insert into sessions values(:i,:w,'forged',1,0)", i=100000 + i, w=f"c{i}"), FULL_EDGES, "100% detected")
structural("Inserted child session of the creator wallet (outward FK only, no declared edge)",
           lambda i: sql("insert into sessions values(:i,:w,'forged',1,0)", i=100000 + i, w=f"c{i}"), [], "0% detected (documented scope)")
structural("Inserted listing for the NFT (reverse edge declared)",
           lambda i: sql("insert into listings values(:i,:t,:w,1)", i=100000 + i, t=f"T{i}", w=f"o{i}"), FULL_EDGES, "100% detected")
structural("Deleted parent row (creator wallet removed, FKs bypassed)",
           lambda i: sql("delete from wallets where address=:w", w=f"c{i}"), FULL_EDGES, "100% detected")
structural("Changed foreign key (nfts.owner re-pointed)",
           lambda i: sql("update nfts set owner=creator where token_id=:t", t=f"T{i}"), FULL_EDGES, "100% detected")
structural("Child moved away (sessions.wallet re-pointed to another wallet)",
           lambda i: sql("update sessions set wallet=:w where id=:i", w=f"o{i}", i=2 * i), FULL_EDGES, "100% detected")
structural("NULL foreign key (nfts.metadata_id set to NULL)",
           lambda i: sql("update nfts set metadata_id=NULL where token_id=:t", t=f"T{i}"), FULL_EDGES, "100% detected")

# cyclic reference nft -> wallet -> nft
sc, spec, _ = fresh()
completed = clean_ok = detected = 0
cyc_outs = []
for i in range(N):
    populate(i, cycle=True)
    o = event(sc, i, spec); cyc_outs.append(o); completed += 1
    clean_ok += not live(sc, i, spec, o)["tampered"]
    sql("update wallets set status='frozen' where address=:w", w=f"c{i}")
    detected += live(sc, i, spec, o)["tampered"]
rec("B", "Cyclic references nfts->wallets->nfts: closure computed and anchored", N, completed, "100% complete")
rec("B", "Cyclic references: clean verification passes", N, clean_ok, "100% pass")
rec("B", "Cyclic references: tamper of a member detected", N, detected, "100% detected")

# schema evolution after commitment
sc, spec, _ = fresh()
outs = run_batch(sc, spec, N)
sql("alter table wallets add column display_name text")
rec("B", "Schema evolution (column added to wallets): live recomputation flags drift", N,
    sum(live(sc, i, spec, outs[i])["tampered"] for i in range(N)), "100% flagged (rows now differ)")
rec("B", "Schema evolution (column added): stored-snapshot verification passes", N,
    sum(sc.verify_ric_snapshot(f"T{i}", outs[i]["commit"])["valid"] for i in range(N)), "100% pass")
sql("alter table wallets drop column display_name")
rec("B", "Schema evolution reverted (column dropped): live verification passes again", N,
    sum(not live(sc, i, spec, outs[i])["tampered"] for i in range(N)), "100% pass")

# ════════════ C. legitimate post-event updates ════════════
vol = {"sessions": ["token", "last_seen"]}
def refresh_session(i):
    sql("update sessions set token=:t,last_seen=last_seen+1 where id in (:a,:b)", t=f"new-{i}", a=2 * i, b=2 * i + 1)

sc, spec, _ = fresh(); outs = run_batch(sc, spec, N)
for i in range(N): refresh_session(i)
rec("C", "Session refresh, full-row commitment, live verification (false-positive rate)", N,
    sum(live(sc, i, spec, outs[i])["tampered"] for i in range(N)), "100% (the live row changed)")
rec("C", "Session refresh, full-row commitment, stored-snapshot verification (false-positive rate)", N,
    sum(not sc.verify_ric_snapshot(f"T{i}", outs[i]["commit"])["valid"] for i in range(N)), "0%")

sc, spec, _ = fresh(ignore_columns=vol); outs = run_batch(sc, spec, N)
for i in range(N): refresh_session(i)
rec("C", "Session refresh, volatile columns excluded, live verification (false-positive rate)", N,
    sum(live(sc, i, spec, outs[i])["tampered"] for i in range(N)), "0%")
for i in range(N): sql("update nft_metadata set token_uri='ipfs://evil' where id=:i", i=i)
rec("C", "Session refresh + real tamper of metadata, volatile columns excluded: tamper detected", N,
    sum(live(sc, i, spec, outs[i])["tampered"] for i in range(N)), "100% detected")
sc, spec, _ = fresh(ignore_columns=vol); outs = run_batch(sc, spec, N)
for i in range(N): sql("update sessions set wallet=:w where id=:i", w=f"o{i}", i=2 * i)
rec("C", "Volatile columns excluded: tamper of a NON-excluded column of the same row detected", N,
    sum(live(sc, i, spec, outs[i])["tampered"] for i in range(N)), "100% detected")

sc, spec, _ = fresh(); outs = run_batch(sc, spec, N)
for i in range(N):
    sql("insert into transactions(wallet,amount,created) values(:w,:a,:c), (:w2,:b,:c)", w=f"c{i}", a=5, w2=f"o{i}", b=-5, c=2)
rec("C", "New transaction-history rows after the event (balance derived from history): false positives", N,
    sum(live(sc, i, spec, outs[i])["tampered"] for i in range(N)), "0%")

# ════════════ D. concurrent writers: isolation level ════════════
class SlowSource(SQLRowSource):
    def fetch(self, ident):
        row = super().fetch(ident); time.sleep(0.0005); return row   # widens the race window by 0.5 ms per read

def concurrency(isolation):
    sc, spec, _ = fresh()
    for i in range(N): populate(i)
    target, stop = {"i": None}, threading.Event()
    def writer():
        while not stop.is_set():
            i = target["i"]
            if i is None: time.sleep(0.0002); continue
            with eng.begin() as c:               # one transaction keeps wallets.ver == sessions.ver
                c.execute(T("update wallets set ver=ver+1 where address in (:c,:o)"), {"c": f"c{i}", "o": f"o{i}"})
                c.execute(T("update sessions set ver=ver+1 where id in (:a,:b)"), {"a": 2 * i, "b": 2 * i + 1})
            time.sleep(rng.random() * 0.001)
    ws = [threading.Thread(target=writer, daemon=True) for _ in range(2)]
    [w.start() for w in ws]
    violations = 0
    for i in range(N):
        target["i"] = i
        with SlowSource(eng, spec, isolation=isolation) as src:
            r = sc.create_ric_commit(f"T{i}", [("nfts", f"T{i}")], spec, src, Clock.next())
        s = r.snapshot
        ok = (s[("wallets", f"c{i}")]["ver"] == s[("sessions", 2 * i)]["ver"]
              and s[("wallets", f"o{i}")]["ver"] == s[("sessions", 2 * i + 1)]["ver"])
        violations += (not ok)
    stop.set(); [w.join() for w in ws]
    return violations

rec("D", "2 concurrent writers, REPEATABLE READ snapshot: commitments over an inconsistent view", N, concurrency("REPEATABLE READ"), "0")
rec("D", "2 concurrent writers, READ COMMITTED reads: commitments over an inconsistent view", N, concurrency("READ COMMITTED"), "> 0")

# ════════════ E. anchoring / recording failures and recovery ════════════
sc, spec, chain = fresh(db_cls=FlakyDB)
db = sc.db
anchor_fail = record_fail = partial_fail = 0
commits, hist_ok = [], 0
for i in range(N):
    populate(i)
    with SQLRowSource(eng, spec) as src:
        pending = sc.create_ric_commit(f"T{i}", [("nfts", f"T{i}")], spec, src, Clock.next())
    if rng.random() < 0.3:                                   # anchoring fails first
        chain.fail = True
        try:
            sc.anchor_ric_result(f"T{i}", "mint", pending)
        except BlockchainAnchorError:
            anchor_fail += 1
        chain.fail = False
        sql("update sessions set token='changed-meanwhile' where id=:i", i=2 * i)   # data changes before the retry
    k = rng.choice([None, None, 0, 1])                       # recording fails at the 1st or the 2nd chain write
    db.fail_at = k
    try:
        out = sc.anchor_ric_result(f"T{i}", "mint", pending)
    except ChainRecordError as e:
        record_fail += 1; partial_fail += (k == 1)
        db.fail_at = None
        sc.record_ric_event(f"T{i}", "mint", pending, e.tx_hash)
        out = {"commit": pending.commit}
    commits.append(out["commit"])
rec("E", "Injected anchoring failures (BlockchainAnchorError, nothing recorded)", N, anchor_fail, "all recoverable")
rec("E", "Injected recording failures after a successful anchor (ChainRecordError)", N, record_fail, "all recoverable")
rec("E", "  of which: entity chain written, global chain failed (partial write)", N, partial_fail, "all recoverable")
rec("E", "Commitments anchored exactly once (no loss, no duplicate)", N, int(len(chain.txs) == N and len(set(chain.txs.values())) == N) * N, "100%")
rec("E", "Anchored commitment equals the original event-time commitment (retry after data change)", N,
    sum(chain.txs[tx] == c for tx, c in zip(sorted(chain.txs), commits)), "100%")
rec("E", "Stored-snapshot verification after recovery", N,
    sum(sc.verify_ric_snapshot(f"T{i}", commits[i])["valid"] for i in range(N)), "100% pass")
try:
    ok_g = sc.detect_tamper(sc.GLOBAL_CHAIN_ID)["valid"]; ok_e = all(sc.detect_tamper(f"T{i}")["valid"] for i in range(N))
except TamperDetectedError:
    ok_g = ok_e = False
rec("E", "Global chain and all entity chains verify after recovery (no false tamper alarm)", 1, int(ok_g and ok_e), "valid")

# ════════════ F. stale blockchain observation (simulated lag) ════════════
sc, spec, chain = fresh(); chain.lag = True
for i in range(N): populate(i)
outs = [event(sc, i, spec) for i in range(N)]
rec("F", "Node view lags: status reported as 'unconfirmed' (not tampering)", N,
    sum(sc.verify_ric_on_chain(o["commit"], o["tx_hash"])["status"] == "unconfirmed" for o in outs), "100%")
chain.visible.update(chain.txs)
rec("F", "After the node catches up: status 'confirmed'", N,
    sum(sc.verify_ric_on_chain(o["commit"], o["tx_hash"])["status"] == "confirmed" for o in outs), "100%")
rec("F", "Wrong commitment presented for an anchored transaction: status 'mismatch'", N,
    sum(sc.verify_ric_on_chain("f" * 64, o["tx_hash"])["status"] == "mismatch" for o in outs), "100%")

# ════════════ G. chain-level tampering ════════════
def chain_trial(kind):
    sc, spec, _ = fresh()
    populate(0)
    for k in range(5):
        with SQLRowSource(eng, spec) as src:
            sc.create_and_anchor_ric("T0", "update", [("nfts", "T0")], spec, src, timestamp=Clock.next())
    with eng.begin() as c:
        ts = [r[0] for r in c.execute(T("select timestamp from spider_chain_events where chain_id='T0' order by timestamp")).fetchall()]
        if kind == "deleted":    c.execute(T("delete from spider_chain_events where chain_id='T0' and timestamp=:t"), {"t": ts[2]})
        if kind == "modified":   c.execute(T("update spider_chain_events set spider_hash=:h where chain_id='T0' and timestamp=:t"), {"h": "f" * 64, "t": ts[2]})
        if kind == "reordered":
            c.execute(T("update spider_chain_events set timestamp=-1 where chain_id='T0' and timestamp=:t"), {"t": ts[1]})
            c.execute(T("update spider_chain_events set timestamp=:a where chain_id='T0' and timestamp=:b"), {"a": ts[1], "b": ts[2]})
            c.execute(T("update spider_chain_events set timestamp=:a where chain_id='T0' and timestamp=-1"), {"a": ts[2]})
    try:
        sc.detect_tamper("T0"); return 0
    except TamperDetectedError:
        return 1
G_N = max(10, N // 4)
for kind in ("deleted", "modified", "reordered"):
    rec("G", f"Chain event {kind} (5-event chain)", G_N, sum(chain_trial(kind) for _ in range(G_N)), "100% detected")
sc, spec, _ = fresh(); populate(0)
for k in range(5):
    with SQLRowSource(eng, spec) as src:
        sc.create_and_anchor_ric("T0", "update", [("nfts", "T0")], spec, src, timestamp=Clock.next())
with eng.begin() as c:
    last = c.execute(T("select max(timestamp) from spider_chain_events where chain_id='T0'")).scalar()
    c.execute(T("delete from spider_chain_events where chain_id='T0' and timestamp=:t"), {"t": last})
try:
    sc.detect_tamper("T0"); tail = 0
except TamperDetectedError:
    tail = 1
rec("G", "Newest chain event removed (tail truncation), links only", 1, tail, "NOT detectable by links alone; needs on-chain cross-check")

env = {"sdk_version": spiderweave.__version__, "python": platform.python_version(), "sqlalchemy": sa.__version__,
       "postgresql": pg_version.split(",")[0], "os": platform.platform(), "cpu_count": os.cpu_count(),
       "seed": a.seed, "n_per_scenario": N, "closure_sizes": sorted(sizes), "closure_tables": sorted(tables_in_closure),
       "runtime_s": round(time.time() - t_start, 1)}
with open(a.out, "w") as f:
    json.dump({"environment": env, "results": RESULTS}, f, indent=2)
print(json.dumps(env, indent=2)); print("wrote", a.out)
