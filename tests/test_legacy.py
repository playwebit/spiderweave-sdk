import pytest
from spiderweave import (SpiderWeave, SpiderHashEngine, TamperDetectedError,
                         AdapterNotConfiguredError)
from spiderweave import utils
CTX = {"token_id": "T1", "user_id": "0xaaa"}


def test_no_tables():
    from conftest import MockDB
    with pytest.raises(AdapterNotConfiguredError):
        SpiderWeave(db_adapter=MockDB()).create_spider_hash("c", CTX)

def test_create_and_anchor(mk):
    _, _, sc = mk(); r = sc.create_and_anchor("T1", "mint", CTX, timestamp=1000)
    assert len(r["spider_hash"]) == 64 and r["tx_hash"].startswith("0x")

def test_verify_clean_and_tamper(mk):
    db, _, sc = mk(); r = sc.create_and_anchor("T1", "mint", CTX, timestamp=1000)
    assert sc.verify("T1", CTX, r["spider_hash"], 1000)["valid"]
    db.tables["wallets"]["balance"] = 9999
    assert sc.verify("T1", CTX, r["spider_hash"], 1000)["tampered"]

def test_verify_deleted_row(mk):
    db, _, sc = mk(); r = sc.create_and_anchor("T1", "mint", CTX, timestamp=1000)
    del db.tables["sessions"]
    assert sc.verify("T1", CTX, r["spider_hash"], 1000)["tampered"]

def test_timestamp_and_anchor_are_bound(mk):
    _, _, sc = mk()
    a = sc.create_spider_hash("T1", CTX, timestamp=1000)["spider_hash"]
    b = sc.create_spider_hash("T1", CTX, timestamp=2000)["spider_hash"]
    assert a != b

def test_clean_chain_is_valid(mk):
    _, _, sc = mk()
    for ts in (1000, 2000, 3000): sc.create_and_anchor("T1", "update", CTX, timestamp=ts)
    assert sc.detect_tamper("T1")["valid"]

def test_chain_deleted_event_detected(mk):
    db, _, sc = mk()
    for ts in (1000, 2000, 3000): sc.create_and_anchor("T1", "update", CTX, timestamp=ts)
    db.events = [e for e in db.events if e["timestamp"] != 2000]
    with pytest.raises(TamperDetectedError): sc.detect_tamper("T1")

def test_chain_modified_event_detected(mk):
    db, _, sc = mk()
    for ts in (1000, 2000, 3000): sc.create_and_anchor("T1", "update", CTX, timestamp=ts)
    db.events[1]["spider_hash"] = "f" * 64
    with pytest.raises(TamperDetectedError): sc.detect_tamper("T1")

def test_engine_generic_and_utils():
    e = SpiderHashEngine(); ctx = {"table_hashes": {"a": "1" * 64}, "previous_hash": "0" * 64}
    r = e.calculate(ctx); assert e.verify(r["spider_hash"], ctx)
    assert e.hash_row({"a": 1, "b": 2}) == e.hash_row({"b": 2, "a": 1})
    assert utils.is_valid_hash("a" * 64) and not utils.is_valid_hash("xyz")
    with pytest.raises(ValueError): utils.sanitize_table_name("x; DROP TABLE y")

def test_anchor_failure_leaves_no_event(mk):
    db, bc, sc = mk(); bc.fail = True
    with pytest.raises(ConnectionError): sc.create_and_anchor("T1", "mint", CTX, timestamp=1000)
    assert db.events == []

def test_zero_primary_key_not_treated_as_missing():
    from spiderweave.adapters.supabase_adapter import SupabaseAdapter
    class C:
        def table(self, *a): return self
        def select(self, *a): return self
        def eq(self, *a): return self
        def limit(self, *a): return self
        def execute(self):
            class R: data = [{"id": 0, "v": "row"}]
            return R()
    ad = SupabaseAdapter.__new__(SupabaseAdapter); ad.client = C()
    assert ad.get_rows_for_event([{"name": "t", "lookup_key": "id"}], {"id": 0})["t"] != {}

def test_sql_identifier_injection_rejected(tmp_path):
    from spiderweave.adapters.postgres_adapter import PostgresAdapter
    ad = PostgresAdapter(f"sqlite:///{tmp_path}/x.db")
    with pytest.raises(ValueError):
        ad.get_rows_for_event([{"name": "wallets; select 1--", "lookup_key": "id"}], {"id": 1})
