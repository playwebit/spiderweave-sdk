"""
End-to-end RICCommit anchoring on an Ethereum test network (e.g. Sepolia).

Reproduces the numbers a reviewer asks for: gas used, effective gas price,
fee, confirmation latency, calldata size, transaction ids, network config.

    export RPC_URL="https://sepolia.infura.io/v3/<key>"      # any Sepolia RPC
    export PRIVATE_KEY="0x..."                               # funded Sepolia test key (never a real-funds key)
    python examples/sepolia_anchor_demo.py --events 20 --out results_sepolia.json

    python examples/sepolia_anchor_demo.py --local            # dry run on an in-process EVM (no ETH needed)
"""
import argparse, json, os, statistics, time
import sqlalchemy as sa
from spiderweave import (SpiderWeave, DependencySpec, SQLRowSource,
                         DeclaredEdge)
from spiderweave.adapters.evm_adapter import EVMAdapter
from spiderweave.adapters.postgres_adapter import PostgresAdapter

ap = argparse.ArgumentParser()
ap.add_argument("--events", type=int, default=10)
ap.add_argument("--out", default="results_evm.json")
ap.add_argument("--db", default="sqlite:///demo_swc.db", help="SQLAlchemy URL (PostgreSQL recommended)")
ap.add_argument("--local", action="store_true", help="in-process EVM, no network")
ap.add_argument("--explorer", default="https://sepolia.etherscan.io/tx/")
a = ap.parse_args()

# ---- demo relational data: an NFT mint touching 5 tables -------------------
eng = sa.create_engine(a.db)
with eng.begin() as c:
    for t in ("audit", "sessions", "nfts", "wallets", "spider_chain_events"):
        c.execute(sa.text(f"drop table if exists {t}"))
    c.execute(sa.text("create table wallets(address text primary key, balance int)"))
    c.execute(sa.text("create table nfts(token_id text primary key, creator text references wallets(address), owner text references wallets(address))"))
    c.execute(sa.text("create table sessions(id int primary key, wallet text references wallets(address), token text)"))
    c.execute(sa.text("create table audit(id int primary key, nft text references nfts(token_id), note text)"))
    c.execute(sa.text("create table spider_chain_events(chain_id text, spider_hash text, event_type text, timestamp bigint, metadata text)"))
    c.execute(sa.text("insert into wallets values('0xaaa',100),('0xbbb',5)"))
    c.execute(sa.text("insert into sessions values(1,'0xaaa','s-a'),(2,'0xbbb','s-b')"))
    for i in range(a.events):
        c.execute(sa.text("insert into nfts values(:t,'0xaaa','0xbbb')"), {"t": f"T{i}"})
        c.execute(sa.text("insert into audit values(:i,:t,'minted')"), {"i": i, "t": f"T{i}"})

spec = DependencySpec.from_sqlalchemy(eng, declared_edges=[
    DeclaredEdge.reverse_fk("wallets", "sessions", "wallet", "address"),
    DeclaredEdge.reverse_fk("nfts", "audit", "nft", "token_id")])

# ---- blockchain adapter -----------------------------------------------------
if a.local:
    from web3 import Web3, EthereumTesterProvider
    w3 = Web3(EthereumTesterProvider()); acct = w3.eth.account.create()
    w3.eth.send_transaction({"from": w3.eth.accounts[0], "to": acct.address, "value": 10**18})
    chain = EVMAdapter(w3=w3, private_key=acct.key.hex())
else:
    chain = EVMAdapter(os.environ["RPC_URL"], private_key=os.environ["PRIVATE_KEY"])

sc = SpiderWeave(PostgresAdapter(a.db), chain)
print("network:", chain.chain_info())

rows = []
for i in range(a.events):
    with SQLRowSource(eng, spec) as src:               # one consistent snapshot per event
        out = sc.create_and_anchor_ric(f"T{i}", "mint", [("nfts", f"T{i}")], spec, src,
                                       timestamp=int(time.time() * 1000))
    cost = chain.get_cost(out["tx_hash"]); v = chain.verify_on_chain(out["tx_hash"])
    assert v["verified"] and v["spider_hash"] == out["commit"]
    rows.append({"event": i, "closure_size": out["closure_size"], "commit": out["commit"],
                 "tx_hash": out["tx_hash"], "explorer": a.explorer + out["tx_hash"],
                 "block": cost["block_number"], "gas_used": cost["gas_used"],
                 "effective_gas_price_wei": cost["effective_gas_price_wei"],
                 "fee_wei": cost["fee_wei"], "fee_eth": cost["fee_wei"] / 1e18,
                 "calldata_bytes": cost["calldata_bytes"],
                 "confirmation_latency_s": cost.get("confirmation_latency_s")})
    print(f"event {i}: gas={cost['gas_used']} fee={cost['fee_wei']/1e18:.8f} ETH tx={out['tx_hash'][:14]}...")

summary = {"network": chain.chain_info(), "events": len(rows), "encoding": chain.encoding,
           "mean_gas": statistics.mean(r["gas_used"] for r in rows),
           "mean_fee_eth": statistics.mean(r["fee_eth"] for r in rows),
           "mean_latency_s": statistics.mean(r["confirmation_latency_s"] for r in rows)}
with open(a.out, "w") as f:
    json.dump({"summary": summary, "events": rows}, f, indent=2)
print(json.dumps(summary, indent=2)); print("wrote", a.out)
