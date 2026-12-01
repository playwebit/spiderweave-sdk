import copy, hashlib
import pytest
from spiderweave.adapters.base_adapter import BaseDBAdapter
from spiderweave.adapters.base_blockchain_adapter import BaseBlockchainAdapter


class MockDB(BaseDBAdapter):
    """In-memory chain-history store following the documented adapter contract."""
    def __init__(self):
        self.tables = {
            "nfts":     {"token_id": "T1", "owner": "0xaaa", "price": 10},
            "wallets":  {"user_id": "0xaaa", "balance": 100},
            "sessions": {"user_id": "0xaaa", "token": "s1"},
        }
        self.events = []
        self.fail_save = False
    def get_row_hash(self, table, row_id): return "0" * 64
    def get_table_chain(self, table, row_id): return []
    def get_chain_history(self, chain_id, before_timestamp=None, limit=50):
        ev = [e for e in self.events if e["chain_id"] == chain_id
              and (before_timestamp is None or e["timestamp"] < before_timestamp)]
        ev.sort(key=lambda e: e["timestamp"], reverse=True)       # newest -> oldest
        return copy.deepcopy(ev[:limit])
    def save_chain_event(self, event):
        if self.fail_save: raise RuntimeError("db down")
        self.events.append(copy.deepcopy(event))
    def get_rows_for_event(self, table_config, event_context):
        out = {}
        for t in table_config:
            row = self.tables.get(t["name"], {}); k = t["lookup_key"]
            out[t["name"]] = copy.deepcopy(row) if row and row.get(k) == event_context.get(k) else {}
        return out


class MockChain(BaseBlockchainAdapter):
    def __init__(self): self.txs = {}; self.fail = False; self.sender = "0xA11CE"; self.now = 0
    def anchor_hash(self, spider_hash, chain_id, event_type, metadata=None):
        if self.fail: raise ConnectionError("node unreachable")
        tx = "0x" + hashlib.sha256((spider_hash + str(len(self.txs))).encode()).hexdigest()
        self.txs[tx] = dict(spider_hash=spider_hash, chain_id=chain_id, sender=self.sender, time=self.now); return tx
    def verify_on_chain(self, tx_hash):
        t = self.txs.get(tx_hash)
        return {"verified": bool(t), "spider_hash": t and t["spider_hash"], "block_number": 1,
                "timestamp": t["time"] if t else 0, "sender": t and t["sender"]}
    def get_anchored_hashes(self, chain_id, limit=50):
        return [v for v in self.txs.values() if v["chain_id"] == chain_id]


@pytest.fixture
def mk():
    from spiderweave import SpiderWeave
    def _mk():
        db, bc = MockDB(), MockChain()
        sc = SpiderWeave(db_adapter=db, blockchain_adapter=bc)
        sc.register_table("nfts", "token_id", True).register_table("wallets", "user_id").register_table("sessions", "user_id")
        return db, bc, sc
    return _mk


# ---------- NFT-marketplace schema used by the RIC tests ----------
@pytest.fixture
def nft_world():
    from spiderweave import DependencySpec, ForeignKey, DeclaredEdge
    tables = {
        "wallets":  {"0xaaa": {"address": "0xaaa", "balance": 100},
                     "0xbbb": {"address": "0xbbb", "balance": 5}},
        "sessions": {1: {"id": 1, "wallet": "0xaaa", "token": "s-a"},
                     2: {"id": 2, "wallet": "0xbbb", "token": "s-b"}},
        "nfts":     {"T1": {"token_id": "T1", "creator": "0xaaa", "owner": "0xbbb",
                            "meta": "ipfs://x"}},
        "audit":    {10: {"id": 10, "nft": "T1", "note": "minted"}},
    }
    pks = {"wallets": "address", "sessions": "id", "nfts": "token_id", "audit": "id"}
    fks = [ForeignKey("nfts", "creator", "wallets"),
           ForeignKey("nfts", "owner", "wallets"),
           ForeignKey("sessions", "wallet", "wallets"),
           ForeignKey("audit", "nft", "nfts")]
    edges = [DeclaredEdge.reverse_fk("wallets", "sessions", "wallet", "address"),
             DeclaredEdge.reverse_fk("nfts", "audit", "nft", "token_id")]
    return tables, pks, fks, edges
