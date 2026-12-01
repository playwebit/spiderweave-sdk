"""
What must an insider change to hide the modification of ONE covered row?

An attacker who knows the protocol and can write to the database (but does not
hold the anchoring account's private key) modifies one row of the closure and
then tries to keep every check quiet. Four attacks, four verifier checks:

  A  modify the row only
  B  A + rewrite the stored commitments, snapshots and links of the target
     event and of EVERY later event, in the entity chain and in the global chain
  C  B + send forged anchoring transactions from the attacker's own account and
     repoint the stored transaction ids
  D  C, but with the anchoring account's key (outside the threat model)

Checks: live recomputation; chain links; on-chain content WITHOUT a sender
check (the behaviour before v1.1.1); on-chain content WITH a sender check.

Needs PostgreSQL and an in-process EVM chain (pip install "web3[tester]"):

    export SW_PG="postgresql+psycopg2://postgres:pw@localhost/swrobust"
    python examples/forgery_eval.py --trials 30 --later 0 10 50 --out forgery_results.json
"""
import argparse, json, os, statistics, time
import sqlalchemy as sa
from web3 import Web3, EthereumTesterProvider
import spiderweave
from spiderweave import (SpiderWeave, DependencySpec, DeclaredEdge, SQLRowSource, TamperDetectedError)
from spiderweave.adapters.evm_adapter import EVMAdapter
from spiderweave.adapters.postgres_adapter import PostgresAdapter

ap = argparse.ArgumentParser()
ap.add_argument("--trials", type=int, default=30)
ap.add_argument("--later", type=int, nargs="+", default=[0, 10, 50], help="numbers of events after the target event")
ap.add_argument("--attacks", nargs="+", default=["A", "B", "C", "D"])
ap.add_argument("--db", default=os.environ.get("SW_PG"))
ap.add_argument("--out", default="forgery_results.json")
a = ap.parse_args()
eng = sa.create_engine(a.db, pool_size=5)
T = sa.text

DDL = """
drop table if exists transactions, audit_log, listings, ownership, sessions, nfts, nft_metadata, wallets, spider_chain_events cascade;
create table wallets(address text primary key, public_key text, status text, ver int default 0, pinned_nft text);
create table nft_metadata(id int primary key, token_uri text, content_hash text);
create table nfts(token_id text primary key, creator text references wallets(address), owner text references wallets(address), metadata_id int references nft_metadata(id));
create table sessions(id int primary key, wallet text references wallets(address), token text, last_seen bigint, ver int default 0);
create table ownership(id int primary key, nft text references nfts(token_id), wallet text references wallets(address), since bigint);
create table listings(id int primary key, nft text references nfts(token_id), seller text references wallets(address), price int);
create table audit_log(id int primary key, nft text references nfts(token_id), action text);
create table spider_chain_events(chain_id text, spider_hash text, event_type text, timestamp bigint, metadata text);
create index on spider_chain_events(chain_id, timestamp);
"""
EDGES = [DeclaredEdge.reverse_fk("wallets", "sessions", "wallet", "address"),
         DeclaredEdge.reverse_fk("nfts", "ownership", "nft", "token_id"),
         DeclaredEdge.reverse_fk("nfts", "listings", "nft", "token_id"),
         DeclaredEdge.reverse_fk("nfts", "audit_log", "nft", "token_id")]

w3 = Web3(EthereumTesterProvider())
def funded():
    acct = w3.eth.account.create()
    w3.eth.send_transaction({"from": w3.eth.accounts[0], "to": acct.address, "value": 10**19})
    return acct
HONEST, ATTACKER = funded(), funded()
honest = EVMAdapter(w3=w3, private_key=HONEST.key.hex())
attacker = EVMAdapter(w3=w3, private_key=ATTACKER.key.hex())
ANCHORS = [("nfts", "T0")]


def reset_and_populate():
    with eng.begin() as c:
        for stmt in [s for s in DDL.split(";\n") if s.strip()]:
            c.execute(T(stmt))
        for w in ("c0", "o0"):
            c.execute(T("insert into wallets(address,public_key,status) values(:a,:k,'active')"), {"a": w, "k": "pk-" + w})
        c.execute(T("insert into nft_metadata values(0,'ipfs://m0','h0')"))
        c.execute(T("insert into nfts values('T0','c0','o0',0)"))
        c.execute(T("insert into sessions values(0,'c0','tok-c0',1,0),(1,'o0','tok-o0',1,0)"))
        c.execute(T("insert into ownership values(0,'T0','o0',5)"))
        c.execute(T("insert into listings values(0,'T0','o0',100)"))
        c.execute(T("insert into audit_log values(0,'T0','mint'),(1,'T0','list')"))


def snapshot_src(spec):
    return SQLRowSource(eng, spec)


def run_trial(k):
    reset_and_populate()
    spec = DependencySpec.from_sqlalchemy(eng, declared_edges=EDGES)
    sc = SpiderWeave(PostgresAdapter(a.db), honest)               # honest application, trusts its own address
    stamps = [1_000_000 + 10 * j for j in range(k + 1)]
    for ts in stamps:
        with snapshot_src(spec) as src:
            sc.create_and_anchor_ric("T0", "update", ANCHORS, spec, src, timestamp=ts)
    return sc, spec, stamps


def row_meta(chain_id, ts):
    with eng.connect() as c:
        r = c.execute(T("select spider_hash, metadata from spider_chain_events where chain_id=:c and timestamp=:t"),
                      {"c": chain_id, "t": ts}).first()
    return r[0], json.loads(r[1])


def tamper_row():
    with eng.begin() as c:
        c.execute(T("update audit_log set action='forged' where id=0"))
    return 1                                                       # database rows written


def rewrite_history(sc, spec, stamps, anchor_with=None):
    """Recompute and overwrite every event from the target onward. Returns (db writes, transactions sent)."""
    writes = txs = 0
    for ts in stamps:
        with snapshot_src(spec) as src:
            res = sc.create_ric_commit("T0", ANCHORS, spec, src, timestamp=ts)   # reads the tampered row and rewritten predecessors
        _, meta = row_meta("T0", ts)
        if anchor_with is not None:
            meta["tx_hash"] = anchor_with.anchor_hash(res.commit, "T0", "update"); txs += 1
        for chain_id, prev, snap in (("T0", res.prev_token, True), (sc.GLOBAL_CHAIN_ID, res.prev_global, False)):
            m = dict(meta); m["previous_hash"] = prev
            if snap:
                m["snapshot"] = res.serializable_snapshot()
            with eng.begin() as c:
                c.execute(T("update spider_chain_events set spider_hash=:h, metadata=:m where chain_id=:c and timestamp=:t"),
                          {"h": res.commit, "m": json.dumps(m), "c": chain_id, "t": ts})
            writes += 1
    return writes, txs


def checks(sc, spec, stamps):
    """True = the check detected the tampering."""
    out = {}
    live = False
    for ts in stamps:
        commit, _ = row_meta("T0", ts)
        with snapshot_src(spec) as src:
            live |= sc.verify_ric_live("T0", ANCHORS, spec, src, commit, ts)["tampered"]
    out["live"] = live
    try:
        sc.detect_tamper("T0"); sc.detect_tamper(sc.GLOBAL_CHAIN_ID); out["links"] = False
    except TamperDetectedError:
        out["links"] = True
    no_sender = SpiderWeave(PostgresAdapter(a.db), EVMAdapter(w3=w3))                       # read-only, no trusted sender
    with_sender = SpiderWeave(PostgresAdapter(a.db), EVMAdapter(w3=w3), trusted_senders=[HONEST.address])
    out["onchain_content"] = not no_sender.verify_all_on_chain("T0")["valid"]
    out["onchain_sender"] = not with_sender.verify_all_on_chain("T0")["valid"]
    return out


def attack(name, k):
    sc, spec, stamps = run_trial(k)
    writes = tamper_row(); txs = 0
    if name in ("B", "C", "D"):
        w, t = rewrite_history(sc, spec, stamps, anchor_with={"B": None, "C": attacker, "D": honest}[name])
        writes += w; txs += t
    return writes, txs, checks(sc, spec, stamps)


results = []
for k in a.later:
    n = a.trials if k <= 10 else max(5, a.trials // 3)
    for name in a.attacks:
        t0 = time.time(); runs = [attack(name, k) for _ in range(n)]
        row = {"attack": name, "later_events": k, "trials": n,
               "db_rows_written": statistics.median(r[0] for r in runs), "transactions_sent": statistics.median(r[1] for r in runs)}
        for key in ("live", "links", "onchain_content", "onchain_sender"):
            row["detected_" + key] = sum(r[2][key] for r in runs)
        row["detected_by_any"] = sum(any(r[2].values()) for r in runs)
        row["seconds"] = round(time.time() - t0, 1)
        results.append(row)
        print(f"k={k:<3} attack {name}: rows written {row['db_rows_written']:>5}, tx {row['transactions_sent']:>3} | detected of {n}: "
              f"live {row['detected_live']}, links {row['detected_links']}, on-chain {row['detected_onchain_content']}, "
              f"on-chain+sender {row['detected_onchain_sender']}, any {row['detected_by_any']}")

env = {"sdk_version": spiderweave.__version__, "chain": "in-process EVM (eth-tester), real signing and mining",
       "postgresql": eng.connect().execute(T("select version()")).scalar().split(",")[0], "trials_per_cell": a.trials}
with open(a.out, "w") as f:
    json.dump({"environment": env, "results": results}, f, indent=2)
print("wrote", a.out)
