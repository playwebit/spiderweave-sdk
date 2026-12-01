"""EVMAdapter against an in-process EVM chain (eth-tester). Skipped without web3[tester]."""
import pytest
web3 = pytest.importorskip("web3"); pytest.importorskip("eth_tester")
from web3 import Web3, EthereumTesterProvider
from spiderweave import SpiderWeave, DependencySpec, ForeignKey, InMemoryRowSource, AdapterNotConfiguredError
from spiderweave.adapters.evm_adapter import EVMAdapter
from conftest import MockDB

COMMIT = "ab" * 32

@pytest.fixture
def chain():
    w3 = Web3(EthereumTesterProvider())
    acct = w3.eth.account.create()
    w3.eth.send_transaction({"from": w3.eth.accounts[0], "to": acct.address, "value": 10**18})
    return w3, acct

def test_compact_anchor_roundtrip_and_cost(chain):
    w3, acct = chain
    a = EVMAdapter(w3=w3, private_key=acct.key.hex())
    tx = a.anchor_hash(COMMIT, "T1", "mint")
    v = a.verify_on_chain(tx)
    assert v["verified"] and v["spider_hash"] == COMMIT
    c = a.get_cost(tx)
    # 32 non-zero calldata bytes: 21,512 gas before Pectra; 22,280 under the EIP-7623 calldata floor (21,000 + 10*128)
    assert c["calldata_bytes"] == 32 and c["gas_used"] in (21512, 22280)
    assert c["fee_wei"] == c["gas_used"] * c["effective_gas_price_wei"] and c["confirmation_latency_s"] >= 0

def test_json_encoding_costs_more_gas(chain):
    w3, acct = chain
    compact = EVMAdapter(w3=w3, private_key=acct.key.hex()); legacy = EVMAdapter(w3=w3, private_key=acct.key.hex(), encoding="json")
    g1 = compact.get_cost(compact.anchor_hash(COMMIT, "T1", "mint"))["gas_used"]
    tx2 = legacy.anchor_hash(COMMIT, "T1", "mint")
    assert legacy.get_cost(tx2)["gas_used"] > g1 and legacy.verify_on_chain(tx2)["spider_hash"] == COMMIT

def test_read_only_adapter_refuses_to_fake_tx(chain):
    w3, _ = chain
    with pytest.raises(AdapterNotConfiguredError): EVMAdapter(w3=w3).anchor_hash(COMMIT, "T1", "mint")
    assert EVMAdapter(w3=w3, simulate=True).anchor_hash(COMMIT, "T1", "mint").startswith("0x")

def test_chain_info(chain):
    w3, _ = chain
    info = EVMAdapter(w3=w3).chain_info(); assert info["chain_id"] and "latest_block" in info

def test_end_to_end_ric_on_evm(chain, nft_world):
    w3, acct = chain; t, pks, fks, edges = nft_world
    sc = SpiderWeave(MockDB(), EVMAdapter(w3=w3, private_key=acct.key.hex()))
    spec = DependencySpec(pks, fks, edges)
    out = sc.create_and_anchor_ric("T1", "mint", [("nfts", "T1")], spec, InMemoryRowSource(t), timestamp=1000)
    onchain = sc.blockchain.verify_on_chain(out["tx_hash"])
    assert onchain["spider_hash"] == out["commit"]                 # one 32-byte value anchors the whole closure
    assert sc.blockchain.get_cost(out["tx_hash"])["calldata_bytes"] == 32


def test_sender_is_reported_and_forged_anchor_detected(chain, nft_world):
    w3, acct = chain; t, pks, fks, edges = nft_world
    attacker = w3.eth.account.create()
    w3.eth.send_transaction({"from": w3.eth.accounts[0], "to": attacker.address, "value": 10**18})
    good_adapter = EVMAdapter(w3=w3, private_key=acct.key.hex())
    sc = SpiderWeave(MockDB(), good_adapter)                          # trusts its own anchoring address by default
    spec = DependencySpec(pks, fks, edges)
    out = sc.create_and_anchor_ric("T1", "mint", [("nfts", "T1")], spec, InMemoryRowSource(t), timestamp=1000)
    assert good_adapter.verify_on_chain(out["tx_hash"])["sender"] == acct.address
    forged = EVMAdapter(w3=w3, private_key=attacker.key.hex()).anchor_hash(out["commit"], "T1", "mint")
    assert sc.verify_ric_on_chain(out["commit"], out["tx_hash"])["status"] == "confirmed"
    assert sc.verify_ric_on_chain(out["commit"], forged)["status"] == "untrusted_sender"
    # a verification-only deployment passes the anchoring account explicitly
    verifier = SpiderWeave(MockDB(), EVMAdapter(w3=w3), trusted_senders=[acct.address])
    assert verifier.verify_ric_on_chain(out["commit"], forged)["status"] == "untrusted_sender"


def test_anchor_count_matches_recorded_events(chain, nft_world):
    w3, acct = chain; t, pks, fks, edges = nft_world
    db = MockDB(); sc = SpiderWeave(db, EVMAdapter(w3=w3, private_key=acct.key.hex()))
    spec = DependencySpec(pks, fks, edges)
    for ts in (1000, 2000, 3000):
        sc.create_and_anchor_ric("T1", "update", [("nfts", "T1")], spec, InMemoryRowSource(t), timestamp=ts)
    assert sc.verify_chain_completeness()["complete"]
    db.events = [e for e in db.events if e["timestamp"] != 3000]      # newest event removed from the history
    r = sc.verify_chain_completeness()
    assert not r["complete"] and r["difference"] == 1
