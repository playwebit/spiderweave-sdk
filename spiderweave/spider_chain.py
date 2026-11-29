"""
spider_chain.py
---------------
SpiderWeave — Main SDK Class

This is the only class developers need to import.
Everything else is wired up internally.

Basic usage:
    from spiderweave import SpiderWeave
    from spiderweave.adapters.supabase_adapter import SupabaseAdapter
    from spiderweave.adapters.playwebit_adapter import PlayWebitAdapter

    sc = SpiderWeave(
        db_adapter=SupabaseAdapter(url="...", key="..."),
        blockchain_adapter=PlayWebitAdapter(node_url="...")
    )

    sc.register_table("nfts",        lookup_key="token_id")
    sc.register_table("wallets",     lookup_key="user_id")
    sc.register_table("sessions",    lookup_key="user_id")
    sc.register_table("marketplace", lookup_key="token_id")

    result = sc.create_and_anchor(
        chain_id="token_abc123",
        event_type="mint",
        event_context={"token_id": "abc123", "user_id": "0xabc"}
    )
"""

import time
from typing import Dict, List, Optional

from spiderweave.spider_hash import SpiderHashEngine
from spiderweave.chain_sequencer import ChainSequencer
from spiderweave.adapters.base_adapter import BaseDBAdapter
from spiderweave.adapters.base_blockchain_adapter import BaseBlockchainAdapter
from spiderweave.exceptions import (
    TamperDetectedError,
    ChainBrokenError,
    AdapterNotConfiguredError,
    BlockchainAnchorError,
    ChainRecordError
)
from spiderweave import ric as _ric


class SpiderWeave:
    """
    Main SpiderWeave SDK class.

    Orchestrates the full Spider Hash lifecycle:
        1. Fetch rows from all registered tables
        2. Hash each row
        3. Mix hashes into one Spider Hash
        4. Anchor Spider Hash on-chain
        5. Record event in chain history

    Works with any database and any blockchain via adapters.
    """

    def __init__(
        self,
        db_adapter: BaseDBAdapter,
        blockchain_adapter: Optional[BaseBlockchainAdapter] = None
    ):
        """
        Args:
            db_adapter:         Any BaseDBAdapter implementation
                                (SupabaseAdapter, PostgresAdapter, or custom)
            blockchain_adapter: Any BaseBlockchainAdapter implementation
                                (PlayWebitAdapter, EVMAdapter, or custom)
                                Optional — you can calculate hashes without anchoring.
        """
        self.db = db_adapter
        self.blockchain = blockchain_adapter
        self.hash_engine = SpiderHashEngine()
        self.sequencer = ChainSequencer(db_adapter=db_adapter)
        self._tables: List[Dict] = []

    def register_table(
        self,
        table_name: str,
        lookup_key: str = "id",
        is_anchor: bool = False
    ) -> "SpiderWeave":
        """
        Register a database table to participate in Spider Hash calculation.

        Call this for every table whose rows should be included
        in the Spider Hash. Order of registration matters —
        tables are hashed in registration order.

        Args:
            table_name: Name of the database table
            lookup_key: Column name used to look up the relevant row
                        e.g. "user_id", "token_id", "order_id"
            is_anchor:  If True, this table's data is used as the
                        primary anchor data (locked into the hash header)

        Returns:
            self — allows chaining: sc.register_table(...).register_table(...)
        """
        self._tables.append({
            "name": table_name,
            "lookup_key": lookup_key,
            "is_anchor": is_anchor
        })
        return self

    def create_spider_hash(
        self,
        chain_id: str,
        event_context: Dict,
        timestamp: Optional[int] = None
    ) -> Dict:
        """
        Calculate a Spider Hash without anchoring it.

        Useful for verification, testing, or when you want
        to anchor manually later.

        Args:
            chain_id:      Identifier for this chain
            event_context: Dict of lookup values
                           e.g. { "token_id": "abc", "user_id": "0xabc" }
            timestamp:     Unix ms timestamp (uses current time if None)

        Returns:
            {
                "spider_hash": str,
                "table_hashes": { table_name: hash },
                "previous_hash": str,
                "timestamp": int
            }
        """
        if not self._tables:
            raise AdapterNotConfiguredError(
                "No tables registered. Call register_table() first."
            )

        if timestamp is None:
            timestamp = int(time.time() * 1000)

        rows = self.db.get_rows_for_event(
            table_config=self._tables,
            event_context=event_context
        )

        table_hashes = {}
        anchor_data = {}

        for table_def in self._tables:
            name = table_def["name"]
            row = rows.get(name, {})
            table_hashes[name] = self.hash_engine.hash_row(row)

            if table_def.get("is_anchor"):
                anchor_data.update(row)

        previous_hash = self.sequencer.get_previous_hash(
            chain_id=chain_id,
            before_timestamp=timestamp
        )

        spider_hash = self.hash_engine.calculate_spider_hash(
            table_hashes=table_hashes,
            previous_hash=previous_hash,
            anchor_data=anchor_data if anchor_data else None,
            timestamp=timestamp
        )

        return {
            "spider_hash": spider_hash,
            "table_hashes": table_hashes,
            "previous_hash": previous_hash,
            "timestamp": timestamp
        }

    def anchor(
        self,
        spider_hash: str,
        chain_id: str,
        event_type: str,
        metadata: Optional[Dict] = None,
        timestamp: Optional[int] = None,
        previous_hash: Optional[str] = None
    ) -> Dict:
        """
        Anchor an existing Spider Hash on-chain.

        Args:
            spider_hash: Hash to anchor (from create_spider_hash)
            chain_id:    Chain identifier
            event_type:  Event label ("mint", "transfer", "update", etc.)
            metadata:    Optional extra data to store
            timestamp:   Unix ms timestamp

        Returns:
            { "tx_hash": str, "spider_hash": str, "chain_id": str }
        """
        if not self.blockchain:
            raise AdapterNotConfiguredError(
                "No blockchain adapter configured. "
                "Pass blockchain_adapter= to SpiderWeave()."
            )

        if timestamp is None:
            timestamp = int(time.time() * 1000)

        tx_hash = self.blockchain.anchor_hash(
            spider_hash=spider_hash,
            chain_id=chain_id,
            event_type=event_type,
            metadata=metadata
        )

        self.sequencer.sequence_event(
            chain_id=chain_id,
            spider_hash=spider_hash,
            event_type=event_type,
            metadata=metadata,
            timestamp=timestamp,
            previous_hash=previous_hash
        )

        return {
            "tx_hash": tx_hash,
            "spider_hash": spider_hash,
            "chain_id": chain_id,
            "event_type": event_type,
            "timestamp": timestamp
        }

    def create_and_anchor(
        self,
        chain_id: str,
        event_type: str,
        event_context: Dict,
        metadata: Optional[Dict] = None,
        timestamp: Optional[int] = None
    ) -> Dict:
        """
        Calculate Spider Hash AND anchor it on-chain in one call.

        This is the main function most developers will use.

        Args:
            chain_id:      Chain identifier (token_id, user_id, etc.)
            event_type:    Event label ("mint", "transfer", "sale", etc.)
            event_context: Lookup values for fetching rows
            metadata:      Optional extra data
            timestamp:     Unix ms timestamp

        Returns:
            {
                "tx_hash": str,
                "spider_hash": str,
                "table_hashes": dict,
                "previous_hash": str,
                "chain_id": str,
                "event_type": str,
                "timestamp": int
            }
        """
        hash_result = self.create_spider_hash(
            chain_id=chain_id,
            event_context=event_context,
            timestamp=timestamp
        )

        anchor_result = self.anchor(
            spider_hash=hash_result["spider_hash"],
            chain_id=chain_id,
            event_type=event_type,
            metadata=metadata,
            timestamp=hash_result["timestamp"],
            previous_hash=hash_result["previous_hash"]
        )

        return {**hash_result, **anchor_result}

    def verify(
        self,
        chain_id: str,
        event_context: Dict,
        stored_hash: str,
        stored_timestamp: int
    ) -> Dict:
        """
        Verify a stored Spider Hash against current database state.

        If any table row has changed since the hash was created,
        this will return tampered=True and show which tables changed.

        Args:
            chain_id:          Chain identifier
            event_context:     Same lookup values used when hash was created
            stored_hash:       The Spider Hash stored on-chain
            stored_timestamp:  Timestamp when the hash was created

        Returns:
            {
                "valid": bool,
                "tampered": bool,
                "broken_tables": list,
                "spider_hash_valid": bool
            }
        """
        current = self.create_spider_hash(
            chain_id=chain_id,
            event_context=event_context,
            timestamp=stored_timestamp
        )

        is_valid = current["spider_hash"] == stored_hash

        return {
            "valid": is_valid,
            "tampered": not is_valid,
            "current_hash": current["spider_hash"],
            "stored_hash": stored_hash,
            "table_hashes": current["table_hashes"]
        }

    def get_chain_history(self, chain_id: str, limit: int = 50) -> List[Dict]:
        """
        Get the full event history for a chain.

        Args:
            chain_id: Chain identifier
            limit:    Max events to return

        Returns:
            List of { spider_hash, event_type, timestamp, ... }
            in chronological order
        """
        return self.sequencer.get_chain_history(
            chain_id=chain_id,
            limit=limit
        )

    def detect_tamper(self, chain_id: str, limit: int = 50) -> Dict:
        """
        Walk the chain history and detect any broken links.

        Args:
            chain_id: Identifier for this chain
            limit:    How many events to check

        Returns:
            {
                "tampered": bool,
                "valid": bool,
                "total_events": int,
                "broken_at": int or None
            }

        Raises:
            TamperDetectedError if tampering is found
        """
        result = self.sequencer.verify_chain_integrity(chain_id=chain_id)

        if not result["valid"]:
            raise TamperDetectedError(
                chain_id=chain_id,
                broken_at=result.get("broken_at"),
                broken_hash=result.get("broken_hash")
            )

        return result

    # ── Relational Integrity Closure (paper, Section 4) ───────

    GLOBAL_CHAIN_ID = "__global__"

    def _chain_inputs(self, chain_id: str, timestamp: int):
        """C_prev (global chain) and C_token (this entity's chain) before tau."""
        return (
            self.sequencer.get_previous_hash(self.GLOBAL_CHAIN_ID, timestamp),
            self.sequencer.get_previous_hash(chain_id, timestamp),
        )

    def create_ric_commit(
        self,
        chain_id: str,
        anchors,
        spec: "_ric.DependencySpec",
        source: "_ric.RowSource",
        timestamp: Optional[int] = None
    ) -> "_ric.RICResult":
        """
        Compute the Relational Integrity Closure of the event and its
        RICCommit (Algorithm 1, Steps 1-4) from ONE snapshot (`source`).
        Does not anchor anything.

        Args:
            chain_id:  per-entity chain (e.g. the token id)
            anchors:   iterable of (table, primary_key_value) anchor rows
            spec:      DependencySpec (foreign keys, declared edges, exclusions)
            source:    a RowSource reading one consistent snapshot
        """
        if timestamp is None:
            timestamp = int(time.time() * 1000)
        prev_global, prev_token = self._chain_inputs(chain_id, timestamp)
        return _ric.ric_commit(anchors, spec, source, timestamp,
                               prev_global, prev_token)

    def create_and_anchor_ric(
        self,
        chain_id: str,
        event_type: str,
        anchors,
        spec: "_ric.DependencySpec",
        source: "_ric.RowSource",
        timestamp: Optional[int] = None,
        store_snapshot: bool = True
    ) -> Dict:
        """
        Compute the RICCommit, anchor ONE 32-byte value on-chain, then
        record the event in the entity chain and the global chain.

        Failure semantics:
          * anchoring fails      -> BlockchainAnchorError; nothing recorded.
                                    Retry with anchor_ric_result(pending) so the
                                    ORIGINAL event-time commitment is anchored.
          * recording fails after a successful anchor -> ChainRecordError
                                    with tx_hash; retry record_ric_event()
                                    only (idempotent), never anchor again.
        """
        if not self.blockchain:
            raise AdapterNotConfiguredError(
                "No blockchain adapter configured. "
                "Pass blockchain_adapter= to SpiderWeave()."
            )
        result = self.create_ric_commit(chain_id, anchors, spec, source, timestamp)
        return self.anchor_ric_result(chain_id, event_type, result, store_snapshot)

    def anchor_ric_result(self, chain_id: str, event_type: str,
                          result: "_ric.RICResult",
                          store_snapshot: bool = True) -> Dict:
        """
        Anchor and record a commitment that was computed earlier by
        create_ric_commit(). Use it to retry after BlockchainAnchorError:
        the retry anchors the ORIGINAL event-time commitment, not a value
        recomputed from the current (possibly updated) database.

        Keep one pending event per chain: later events on the same chain
        must wait until this one is anchored, because each commitment
        embeds its predecessor.
        """
        if not self.blockchain:
            raise AdapterNotConfiguredError(
                "No blockchain adapter configured. "
                "Pass blockchain_adapter= to SpiderWeave()."
            )
        try:
            tx_hash = self.blockchain.anchor_hash(
                spider_hash=result.commit, chain_id=chain_id,
                event_type=event_type, metadata=None
            )
        except Exception as e:
            raise BlockchainAnchorError(result.commit, e) from e

        self.record_ric_event(chain_id, event_type, result, tx_hash, store_snapshot)
        return {
            "commit": result.commit,
            "tx_hash": tx_hash,
            "closure_size": result.closure_size,
            "members": result.members,
            "timestamp": result.timestamp,
            "result": result,
        }

    def record_ric_event(self, chain_id: str, event_type: str,
                         result: "_ric.RICResult", tx_hash: str,
                         store_snapshot: bool = True) -> None:
        """Record an anchored RICCommit in the entity and global chains."""
        meta = {"tx_hash": tx_hash, "kind": "ric",
                "closure_size": result.closure_size}
        if store_snapshot:
            meta["snapshot"] = result.serializable_snapshot()
        try:
            self._record_once(chain_id, event_type, result, dict(meta),
                              result.prev_token)
            self._record_once(self.GLOBAL_CHAIN_ID, event_type, result,
                              {k: v for k, v in meta.items() if k != "snapshot"},
                              result.prev_global)
        except Exception as e:
            raise ChainRecordError(result.commit, tx_hash, e) from e

    def _record_once(self, chain_id, event_type, result, meta, previous_hash):
        """Idempotent write: a retry after a partial failure never duplicates."""
        last = self.sequencer.db.get_chain_history(
            chain_id=chain_id, before_timestamp=result.timestamp + 1, limit=1)
        if last and last[0].get("spider_hash") == result.commit \
                and last[0].get("timestamp") == result.timestamp:
            return
        self.sequencer.sequence_event(chain_id, result.commit, event_type, meta,
                                      result.timestamp, previous_hash=previous_hash)

    def verify_ric_live(
        self,
        chain_id: str,
        anchors,
        spec: "_ric.DependencySpec",
        source: "_ric.RowSource",
        stored_commit: str,
        stored_timestamp: int,
        stored_member_hashes: Optional[Dict] = None
    ) -> Dict:
        """
        Recompute the commitment from the CURRENT database state. This
        flags legitimate post-event updates as well as tampering; if
        `stored_member_hashes` is given, the changed / added / removed
        members are reported.
        """
        current = self.create_ric_commit(chain_id, anchors, spec, source,
                                         stored_timestamp)
        out = {"valid": current.commit == stored_commit,
               "current_commit": current.commit,
               "stored_commit": stored_commit}
        out["tampered"] = not out["valid"]
        if stored_member_hashes is not None and not out["valid"]:
            out["diff"] = _ric.diff_members(stored_member_hashes,
                                            current.member_hashes)
        return out

    def verify_ric_on_chain(self, commit: str, tx_hash: str) -> Dict:
        """
        Compare a commitment with what the blockchain shows for `tx_hash`.

        status:
          "confirmed"   the transaction is mined and carries `commit`
          "mismatch"    the transaction is mined and carries a DIFFERENT value
          "unconfirmed" the transaction is not visible (pending, or the node
                        view is stale); this is NOT evidence of tampering and
                        should be retried later
        """
        if not self.blockchain:
            raise AdapterNotConfiguredError("No blockchain adapter configured.")
        v = self.blockchain.verify_on_chain(tx_hash)
        anchored = v.get("spider_hash")
        if v.get("verified") and anchored:
            return {"status": "confirmed" if anchored == commit else "mismatch",
                    "anchored": anchored, "block_number": v.get("block_number")}
        return {"status": "unconfirmed", "detail": v.get("error")}

    def verify_ric_snapshot(self, chain_id: str, stored_commit: str) -> Dict:
        """
        Verify the committed snapshot kept in the chain history against the
        anchored commitment. Unaffected by legitimate later updates to the
        live rows; detects tampering with the stored snapshot.
        """
        for ev in self.sequencer.get_chain_history(chain_id, limit=10000):
            if ev.get("spider_hash") != stored_commit:
                continue
            meta = ev.get("metadata") or {}
            if isinstance(meta, str):
                import json as _json
                meta = _json.loads(meta)
            snap = meta.get("snapshot")
            if snap is None:
                return {"valid": False, "reason": "no snapshot stored"}
            prev_token = ChainSequencer._event_previous_hash(ev)
            prev_global = ""
            for g in self.sequencer.get_chain_history(self.GLOBAL_CHAIN_ID, limit=10000):
                if g.get("spider_hash") == stored_commit:
                    prev_global = ChainSequencer._event_previous_hash(g)
            ok = _ric.verify_snapshot(stored_commit, snap, ev["timestamp"],
                                      prev_global, prev_token)
            return {"valid": ok, "tampered": not ok}
        return {"valid": False, "reason": "commitment not found in chain history"}

    @property
    def registered_tables(self) -> List[str]:
        """List of currently registered table names."""
        return [t["name"] for t in self._tables]
