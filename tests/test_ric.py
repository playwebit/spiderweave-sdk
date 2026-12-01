import json, pytest
from spiderweave import (DependencySpec, ForeignKey, DeclaredEdge, InMemoryRowSource,
                         ric_commit, compute_closure, verify_snapshot, diff_members,
                         SpiderWeave, TamperDetectedError, BlockchainAnchorError, ChainRecordError)
from spiderweave.ric import member_hash, canonical_json


def spec_of(w, with_reverse=True, exclude=None):
    t, pks, fks, edges = w
    return DependencySpec(pks, fks, edges if with_reverse else [], exclude or (lambda i: False))

def src(w, mutate=None):
    import copy
    t = copy.deepcopy(w[0])
    if mutate: mutate(t)
    return InMemoryRowSource(t)

NFT = [("nfts", "T1")]


# ---- Reviewer 1, point 1: traversal direction & completeness ----
def test_outward_fk_closure(nft_world):
    c = compute_closure(NFT, spec_of(nft_world, with_reverse=False), src(nft_world))
    assert c == {("nfts", "T1"), ("wallets", "0xaaa"), ("wallets", "0xbbb")}

def test_wallet_does_not_find_sessions_without_declared_reverse_edge(nft_world):
    c = compute_closure([("wallets", "0xaaa")], spec_of(nft_world, with_reverse=False), src(nft_world))
    assert c == {("wallets", "0xaaa")}                       # scope is explicit, not assumed

def test_declared_reverse_edge_reaches_children(nft_world):
    c = compute_closure([("wallets", "0xaaa")], spec_of(nft_world), src(nft_world))
    assert ("sessions", 1) in c and ("sessions", 2) not in c

def test_full_event_closure_with_declared_edges(nft_world):
    c = compute_closure(NFT, spec_of(nft_world), src(nft_world))
    assert {("sessions", 1), ("sessions", 2), ("audit", 10)} <= c and len(c) == 6


# ---- Reviewer 1, point 4: exclusion rules / semantic relevance ----
def test_exclusion_predicate(nft_world):
    c = compute_closure(NFT, spec_of(nft_world, exclude=lambda i: i[0] == "audit"), src(nft_world))
    assert not any(t == "audit" for t, _ in c)


# ---- acyclic assumption removed ----
def test_cycles_terminate():
    tables = {"a": {1: {"id": 1, "b": 1}}, "b": {1: {"id": 1, "a": 1, "self": 1}}}
    spec = DependencySpec({"a": "id", "b": "id"},
                          [ForeignKey("a", "b", "b"), ForeignKey("b", "a", "a"), ForeignKey("b", "self", "b")])
    assert compute_closure([("a", 1)], spec, InMemoryRowSource(tables)) == {("a", 1), ("b", 1)}

def test_null_foreign_key_is_skipped(nft_world):
    def m(t): t["nfts"]["T1"]["owner"] = None
    c = compute_closure(NFT, spec_of(nft_world, with_reverse=False), src(nft_world, m))
    assert c == {("nfts", "T1"), ("wallets", "0xaaa")}


# ---- Reviewer 1, point 7: insert / delete / dangling ----
def test_absent_row_is_hashed_as_null_and_stays_in_closure(nft_world):
    def m(t): del t["wallets"]["0xbbb"]
    r = ric_commit(NFT, spec_of(nft_world, False), src(nft_world, m), 1000)
    assert ("wallets", "0xbbb") in r.members and r.snapshot[("wallets", "0xbbb")] is None
    assert r.member_hashes[("wallets", "0xbbb")] == member_hash(("wallets", "0xbbb"), None)

def test_deleted_parent_detected(nft_world):
    base = ric_commit(NFT, spec_of(nft_world), src(nft_world), 1000)
    def m(t): del t["wallets"]["0xaaa"]
    after = ric_commit(NFT, spec_of(nft_world), src(nft_world, m), 1000)
    assert after.commit != base.commit
    assert diff_members(base.member_hashes, after.member_hashes)["changed"]

def test_inserted_child_detected_when_reverse_edge_declared(nft_world):
    base = ric_commit(NFT, spec_of(nft_world), src(nft_world), 1000)
    def m(t): t["sessions"][3] = {"id": 3, "wallet": "0xaaa", "token": "forged"}
    after = ric_commit(NFT, spec_of(nft_world), src(nft_world, m), 1000)
    assert after.commit != base.commit
    assert diff_members(base.member_hashes, after.member_hashes)["added"] == [("sessions", 3)]

def test_inserted_child_NOT_detected_without_reverse_edge(nft_world):
    s = spec_of(nft_world, with_reverse=False)
    base = ric_commit(NFT, s, src(nft_world), 1000)
    def m(t): t["sessions"][3] = {"id": 3, "wallet": "0xaaa", "token": "forged"}
    assert ric_commit(NFT, s, src(nft_world, m), 1000).commit == base.commit   # documented limitation

def test_changed_foreign_key_detected(nft_world):
    base = ric_commit(NFT, spec_of(nft_world), src(nft_world), 1000)
    def m(t): t["nfts"]["T1"]["owner"] = "0xaaa"
    assert ric_commit(NFT, spec_of(nft_world), src(nft_world, m), 1000).commit != base.commit


# ---- Theorems 4.1 / 4.2 behaviour ----
@pytest.mark.parametrize("table,key,field,val", [
    ("wallets", "0xaaa", "balance", 1), ("sessions", 1, "token", "x"),
    ("nfts", "T1", "meta", "ipfs://evil"), ("audit", 10, "note", "edited")])
def test_any_member_change_changes_commit(nft_world, table, key, field, val):
    base = ric_commit(NFT, spec_of(nft_world), src(nft_world), 1000)
    def m(t): t[table][key][field] = val
    after = ric_commit(NFT, spec_of(nft_world), src(nft_world, m), 1000)
    assert after.commit != base.commit
    assert diff_members(base.member_hashes, after.member_hashes)["changed"] == [(table, key)]

def test_determinism_and_order_independence(nft_world):
    a = ric_commit([("nfts", "T1"), ("audit", 10)], spec_of(nft_world), src(nft_world), 1000)
    b = ric_commit([("audit", 10), ("nfts", "T1")], spec_of(nft_world), src(nft_world), 1000)
    assert a.commit == b.commit and len(a.commit) == 64
    assert canonical_json({"b": 1, "a": 2}) == canonical_json({"a": 2, "b": 1}) == '{"a":2,"b":1}'

def test_member_hash_binds_table_and_key():
    row = {"x": 1}
    assert member_hash(("a", 1), row) != member_hash(("b", 1), row) != member_hash(("a", 2), row)

def test_timestamp_and_chain_inputs_bound(nft_world):
    s = spec_of(nft_world)
    base = ric_commit(NFT, s, src(nft_world), 1000)
    assert ric_commit(NFT, s, src(nft_world), 1001).commit != base.commit
    assert ric_commit(NFT, s, src(nft_world), 1000, prev_global="1" * 64).commit != base.commit
    assert ric_commit(NFT, s, src(nft_world), 1000, prev_token="2" * 64).commit != base.commit

def test_snapshot_isolated_from_later_writes(nft_world):
    tables = nft_world[0]
    source = InMemoryRowSource(tables)
    tables["wallets"]["0xaaa"]["balance"] = 1          # writer after snapshot taken
    assert source.fetch(("wallets", "0xaaa"))["balance"] == 100


# ---- Reviewer 1, point 6: legitimate post-event updates ----
def run_event(nft_world, mk):
    db, bc, sc = mk()
    s = spec_of(nft_world)
    out = sc.create_and_anchor_ric("T1", "mint", NFT, s, src(nft_world), timestamp=1000)
    return sc, s, out

def test_legit_update_live_flags_snapshot_passes(nft_world, mk):
    sc, s, out = run_event(nft_world, mk)
    legit = lambda t: t["sessions"][1].__setitem__("token", "refreshed")     # normal session refresh
    live = sc.verify_ric_live("T1", NFT, s, src(nft_world, legit), out["commit"], 1000,
                              out["result"].member_hashes)
    assert live["tampered"] and live["diff"]["changed"] == [("sessions", 1)]  # live state drifted
    assert sc.verify_ric_snapshot("T1", out["commit"])["valid"]               # committed snapshot intact

def test_tampered_stored_snapshot_detected(nft_world, mk):
    db, bc, sc = mk(); s = spec_of(nft_world)
    out = sc.create_and_anchor_ric("T1", "mint", NFT, s, src(nft_world), timestamp=1000)
    ev = [e for e in db.events if e["chain_id"] == "T1"][0]
    snap = json.loads(ev["metadata"]["snapshot"]); snap[0]["row"] = {"forged": True}
    ev["metadata"]["snapshot"] = json.dumps(snap)
    assert not sc.verify_ric_snapshot("T1", out["commit"])["valid"]


# ---- chain linking ----
def test_ric_chain_links_and_deletion(nft_world, mk):
    db, bc, sc = mk(); s = spec_of(nft_world)
    for ts in (1000, 2000, 3000):
        sc.create_and_anchor_ric("T1", "update", NFT, s, src(nft_world), timestamp=ts)
    assert sc.detect_tamper("T1")["valid"] and sc.detect_tamper(sc.GLOBAL_CHAIN_ID)["valid"]
    db.events = [e for e in db.events if not (e["chain_id"] == "T1" and e["timestamp"] == 2000)]
    with pytest.raises(TamperDetectedError): sc.detect_tamper("T1")

def test_ric_chain_reorder_detected(nft_world, mk):
    db, bc, sc = mk(); s = spec_of(nft_world)
    for ts in (1000, 2000, 3000):
        sc.create_and_anchor_ric("T1", "update", NFT, s, src(nft_world), timestamp=ts)
    t1 = [e for e in db.events if e["chain_id"] == "T1"]
    t1[0]["timestamp"], t1[1]["timestamp"] = t1[1]["timestamp"], t1[0]["timestamp"]
    with pytest.raises(TamperDetectedError): sc.detect_tamper("T1")


# ---- Reviewer 1, point 8: anchoring failure / recovery ----
def test_anchor_failure_records_nothing_and_is_retryable(nft_world, mk):
    db, bc, sc = mk(); s = spec_of(nft_world); bc.fail = True
    with pytest.raises(BlockchainAnchorError): sc.create_and_anchor_ric("T1", "mint", NFT, s, src(nft_world), timestamp=1000)
    assert db.events == []
    bc.fail = False
    assert sc.create_and_anchor_ric("T1", "mint", NFT, s, src(nft_world), timestamp=1000)["tx_hash"]

def test_record_failure_after_anchor_is_recoverable(nft_world, mk):
    db, bc, sc = mk(); s = spec_of(nft_world); db.fail_save = True
    with pytest.raises(ChainRecordError) as ei:
        sc.create_and_anchor_ric("T1", "mint", NFT, s, src(nft_world), timestamp=1000)
    err = ei.value
    assert err.tx_hash in bc.txs and len(bc.txs) == 1               # anchored exactly once
    db.fail_save = False
    res = sc.create_ric_commit("T1", NFT, s, src(nft_world), 1000)
    sc.record_ric_event("T1", "mint", res, err.tx_hash)             # retry record only
    assert sc.detect_tamper("T1")["valid"] and len(bc.txs) == 1


# ---- SQL row source + schema reflection (SQLite here; PostgreSQL in CI) ----
def test_sql_source_and_reflection(tmp_path):
    import sqlalchemy as sa
    eng = sa.create_engine(f"sqlite:///{tmp_path}/r.db")
    with eng.begin() as c:
        c.execute(sa.text("create table wallets(address text primary key, balance int)"))
        c.execute(sa.text("create table nfts(token_id text primary key, owner text references wallets(address))"))
        c.execute(sa.text("create table zero(id integer primary key, w text references wallets(address))"))
        c.execute(sa.text("insert into wallets values('0xaaa',100)"))
        c.execute(sa.text("insert into nfts values('T1','0xaaa')"))
        c.execute(sa.text("insert into zero values(0,'0xaaa')"))
    from spiderweave import SQLRowSource
    spec = DependencySpec.from_sqlalchemy(eng)
    with SQLRowSource(eng, spec) as s:
        r = ric_commit([("nfts", "T1"), ("zero", 0)], spec, s, 1000)   # primary key 0 works
    assert set(r.members) == {("nfts", "T1"), ("wallets", "0xaaa"), ("zero", 0)}


# ---- frequently changing columns (ignore_columns) ----
def test_ignored_volatile_column_does_not_change_commit(nft_world):
    t, pks, fks, edges = nft_world
    s = DependencySpec(pks, fks, edges, ignore_columns={"sessions": ["token"]})
    base = ric_commit(NFT, s, src(nft_world), 1000)
    def m(t): t["sessions"][1]["token"] = "refreshed"
    assert ric_commit(NFT, s, src(nft_world, m), 1000).commit == base.commit
    assert "token" not in base.snapshot[("sessions", 1)]

def test_non_ignored_column_still_detected(nft_world):
    t, pks, fks, edges = nft_world
    s = DependencySpec(pks, fks, edges, ignore_columns={"sessions": ["token"]})
    base = ric_commit(NFT, s, src(nft_world), 1000)
    def m(t): t["sessions"][1]["wallet"] = "0xbbb"
    assert ric_commit(NFT, s, src(nft_world, m), 1000).commit != base.commit

def test_verify_ric_on_chain_statuses(nft_world, mk):
    db, bc, sc = mk(); s = spec_of(nft_world)
    out = sc.create_and_anchor_ric("T1", "mint", NFT, s, src(nft_world), timestamp=1000)
    assert sc.verify_ric_on_chain(out["commit"], out["tx_hash"])["status"] == "confirmed"
    assert sc.verify_ric_on_chain("f" * 64, out["tx_hash"])["status"] == "mismatch"
    assert sc.verify_ric_on_chain(out["commit"], "0xdeadbeef")["status"] == "unconfirmed"


def test_pending_commit_retry_anchors_original_event_state(nft_world, mk):
    db, bc, sc = mk(); s = spec_of(nft_world)
    pending = sc.create_ric_commit("T1", NFT, s, src(nft_world), 1000)     # computed at event time
    bc.fail = True
    with pytest.raises(BlockchainAnchorError): sc.anchor_ric_result("T1", "mint", pending)
    bc.fail = False                                                       # node back; data may have changed meanwhile
    out = sc.anchor_ric_result("T1", "mint", pending)
    assert out["commit"] == pending.commit and sc.verify_ric_snapshot("T1", pending.commit)["valid"]


def test_record_retry_after_partial_failure_is_idempotent(nft_world, mk):
    db, bc, sc = mk(); s = spec_of(nft_world)
    pending = sc.create_ric_commit("T1", NFT, s, src(nft_world), 1000)
    calls = {"n": 0}; orig = db.save_chain_event
    def flaky(ev):                       # entity write succeeds, global write fails
        calls["n"] += 1
        if calls["n"] == 2: raise RuntimeError("db down")
        orig(ev)
    db.save_chain_event = flaky
    with pytest.raises(ChainRecordError) as ei: sc.anchor_ric_result("T1", "mint", pending)
    db.save_chain_event = orig
    sc.record_ric_event("T1", "mint", pending, ei.value.tx_hash)
    assert len([e for e in db.events if e["chain_id"] == "T1"]) == 1          # no duplicate entity event
    assert sc.detect_tamper("T1")["valid"] and sc.detect_tamper(sc.GLOBAL_CHAIN_ID)["valid"]


# ---- v1.1.1: authenticate the anchoring account, timing, completeness ----
from spiderweave import SpiderWeave as _SW

def test_forged_anchor_from_other_sender_is_rejected(nft_world, mk):
    db, bc, sc = mk(); s = spec_of(nft_world)
    good = sc.create_and_anchor_ric("T1", "mint", NFT, s, src(nft_world), timestamp=1000)
    bc.sender = "0xBADBAD"                                           # attacker anchors the same commitment
    forged_tx = bc.anchor_hash(good["commit"], "T1", "mint")
    trusted = ["0xa11ce"]                                             # case-insensitive
    assert sc.verify_ric_on_chain(good["commit"], good["tx_hash"], trusted_senders=trusted)["status"] == "confirmed"
    assert sc.verify_ric_on_chain(good["commit"], forged_tx, trusted_senders=trusted)["status"] == "untrusted_sender"
    unchecked = sc.verify_ric_on_chain(good["commit"], forged_tx)    # no trusted sender known
    assert unchecked["status"] == "confirmed" and unchecked["sender_checked"] is False

def test_trusted_senders_constructor_default(nft_world, mk):
    from conftest import MockDB, MockChain
    db, bc = MockDB(), MockChain()
    sc = _SW(db, bc, trusted_senders=["0xA11CE"])
    s = spec_of(nft_world)
    out = sc.create_and_anchor_ric("T1", "mint", NFT, s, src(nft_world), timestamp=1000)
    assert sc.verify_ric_on_chain(out["commit"], out["tx_hash"])["status"] == "confirmed"
    bc.sender = "0xBADBAD"; forged = bc.anchor_hash(out["commit"], "T1", "mint")
    assert sc.verify_ric_on_chain(out["commit"], forged)["status"] == "untrusted_sender"

def test_anchor_timing_checks(nft_world, mk):
    db, bc, sc = mk(); s = spec_of(nft_world)
    bc.now = 1000                                                      # block time 1000 s
    out = sc.create_and_anchor_ric("T1", "mint", NFT, s, src(nft_world), timestamp=1_000_000)   # tau = 1000 s
    ok = sc.verify_ric_on_chain(out["commit"], out["tx_hash"], event_timestamp=1_000_000, max_anchor_delay_s=60)
    assert ok["status"] == "confirmed"
    assert sc.verify_ric_on_chain(out["commit"], out["tx_hash"], event_timestamp=100_000_000, max_anchor_delay_s=60)["status"] == "early_anchor"
    assert sc.verify_ric_on_chain(out["commit"], out["tx_hash"], event_timestamp=100_000, max_anchor_delay_s=60)["status"] == "late_anchor"

def test_history_rewrite_with_forged_anchors_is_caught_by_sender_check(nft_world, mk):
    db, bc, sc = mk(); s = spec_of(nft_world)
    for ts in (1000, 2000, 3000):
        sc.create_and_anchor_ric("T1", "update", NFT, s, src(nft_world), timestamp=ts)
    assert sc.verify_all_on_chain("T1", trusted_senders=["0xA11CE"])["valid"]
    bc.sender = "0xBADBAD"                                           # attacker re-anchors a rewritten history
    for e in db.events:
        e["spider_hash"] = "e" * 63 + str(e["timestamp"] // 1000)
        e["metadata"]["tx_hash"] = bc.anchor_hash(e["spider_hash"], e["chain_id"], "update")
    r = sc.verify_all_on_chain("T1", trusted_senders=["0xA11CE"])
    assert not r["valid"] and all(x["status"] == "untrusted_sender" for x in r["problems"])
    assert sc.verify_all_on_chain("T1")["valid"]                      # without a trusted sender the forgery goes unnoticed
