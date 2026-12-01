"""
adapters/evm_adapter.py
------------------------
EVM Blockchain Adapter — SpiderWeave SDK

Works with any EVM-compatible chain (Ethereum mainnet / Sepolia / Holesky,
Polygon, BNB Chain, Avalanche, private EVM networks).

    pip install spiderweave[evm]

Usage (Sepolia testnet):
    from spiderweave.adapters.evm_adapter import EVMAdapter

    adapter = EVMAdapter(
        rpc_url="https://sepolia.infura.io/v3/YOUR_KEY",   # or any Sepolia RPC
        private_key="0x...",                               # funded test account
    )
    tx = adapter.anchor_hash(commit, chain_id="T1", event_type="mint")
    print(adapter.get_cost(tx))   # gas used, effective gas price, fee, latency

Anchoring encodings (transaction input data):
    "compact" (default)  the raw 32-byte digest only. Intrinsic gas is
                         21,000 + 16 gas per non-zero calldata byte.
    "json"               legacy v1.0 JSON payload (digest + chain id + event
                         label); larger calldata, so more gas.

Without a private key the adapter is read-only: anchor_hash() raises
AdapterNotConfiguredError unless simulate=True was requested explicitly.
A simulated transaction hash is never produced silently.
"""

import json
import time
import hashlib
from typing import Dict, Optional, List

from spiderweave.adapters.base_blockchain_adapter import BaseBlockchainAdapter
from spiderweave.exceptions import AdapterNotConfiguredError


def _hex(h) -> str:
    """0x-prefixed hex of HexBytes/bytes across web3 v6, v7 and v8."""
    s = h.hex() if hasattr(h, "hex") else str(h)
    return s if s.startswith("0x") else "0x" + s


class EVMAdapter(BaseBlockchainAdapter):
    """
    EVM implementation of BaseBlockchainAdapter. Anchors a commitment as the
    input data of a zero-value transaction and records the cost of every
    anchoring transaction in `self.costs`.
    """

    def __init__(
        self,
        rpc_url: Optional[str] = None,
        private_key: Optional[str] = None,
        contract_address: Optional[str] = None,
        w3=None,
        encoding: str = "compact",
        simulate: bool = False,
        wait_for_receipt: bool = True,
        receipt_timeout: int = 180,
    ):
        """
        Args:
            rpc_url:          RPC endpoint (ignored when `w3` is given)
            private_key:      key of a funded account used to sign anchors
            contract_address: optional destination; defaults to the sender
            w3:               a ready web3.Web3 instance (for tests / custom providers)
            encoding:         "compact" (32-byte digest) or "json" (legacy)
            simulate:         allow fake tx hashes when no private key is set
            wait_for_receipt: block until the transaction is mined
            receipt_timeout:  seconds to wait for the receipt
        """
        if encoding not in ("compact", "json"):
            raise ValueError("encoding must be 'compact' or 'json'")
        if w3 is None:
            try:
                from web3 import Web3
            except ImportError:
                raise ImportError("web3 package not installed. Run: pip install web3")
            if not rpc_url:
                raise ValueError("rpc_url or w3 is required")
            w3 = Web3(Web3.HTTPProvider(rpc_url))
            if not w3.is_connected():
                raise ConnectionError(f"Could not connect to EVM node at {rpc_url}")
        self.w3 = w3
        self.rpc_url = rpc_url
        self.private_key = private_key
        self.contract_address = contract_address
        self.encoding = encoding
        self.simulate = simulate
        self.wait_for_receipt = wait_for_receipt
        self.receipt_timeout = receipt_timeout
        self.costs: Dict[str, Dict] = {}

    # ── anchoring ────────────────────────────────────────────

    def _calldata(self, spider_hash: str, chain_id: str, event_type: str) -> bytes:
        if self.encoding == "compact":
            return bytes.fromhex(spider_hash)            # exactly 32 bytes
        payload = {"type": "spider_hash", "hash": spider_hash,
                   "chain_id": chain_id, "event": event_type,
                   "ts": int(time.time() * 1000)}
        return json.dumps(payload).encode()

    def anchor_hash(
        self,
        spider_hash: str,
        chain_id: str,
        event_type: str,
        metadata: Optional[Dict] = None
    ) -> str:
        """Anchor `spider_hash` on-chain and return the transaction hash."""
        if not self.private_key:
            if self.simulate:
                return self._simulate_tx_hash(spider_hash)
            raise AdapterNotConfiguredError(
                "EVMAdapter has no private_key, so it is read-only. "
                "Pass private_key=..., or simulate=True for fake tx hashes."
            )
        if len(spider_hash) != 64:
            raise ValueError("spider_hash must be a 64-character hex string")

        w3 = self.w3
        account = w3.eth.account.from_key(self.private_key)
        data = self._calldata(spider_hash, chain_id, event_type)

        tx = {
            "from": account.address,
            "to": self.contract_address or account.address,
            "value": 0,
            "data": "0x" + data.hex(),
            "nonce": w3.eth.get_transaction_count(account.address, "pending"),
            "chainId": w3.eth.chain_id,
        }
        latest = w3.eth.get_block("latest")
        base_fee = latest.get("baseFeePerGas") if hasattr(latest, "get") else None
        if base_fee is not None:                         # EIP-1559 network
            try:
                tip = w3.eth.max_priority_fee
            except Exception:
                tip = 1_000_000_000
            tx["maxPriorityFeePerGas"] = tip
            tx["maxFeePerGas"] = 2 * base_fee + tip
        else:
            tx["gasPrice"] = w3.eth.gas_price
        tx["gas"] = int(w3.eth.estimate_gas(tx) * 1.1)

        signed = w3.eth.account.sign_transaction(tx, self.private_key)
        raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
        t0 = time.time()
        tx_hash = _hex(w3.eth.send_raw_transaction(raw))

        info = {"submitted_at": t0, "calldata_bytes": len(data),
                "gas_limit": tx["gas"], "encoding": self.encoding}
        if self.wait_for_receipt:
            receipt = w3.eth.wait_for_transaction_receipt(
                tx_hash, timeout=self.receipt_timeout)
            info["confirmation_latency_s"] = time.time() - t0
            info.update(self._cost_from_receipt(receipt))
            self.costs[tx_hash] = info
            if info["status"] != 1:
                raise RuntimeError(f"Anchoring transaction {tx_hash} reverted")
        else:
            self.costs[tx_hash] = info
        return tx_hash

    # ── verification and costs ───────────────────────────────

    @staticmethod
    def _cost_from_receipt(receipt) -> Dict:
        g = lambda k: receipt[k] if k in receipt else getattr(receipt, k, None)
        gas_used = g("gasUsed")
        price = g("effectiveGasPrice")
        return {"status": g("status"), "gas_used": gas_used,
                "effective_gas_price_wei": price,
                "fee_wei": None if gas_used is None or price is None else gas_used * price,
                "block_number": g("blockNumber")}

    def get_cost(self, tx_hash: str) -> Dict:
        """
        Gas used, effective gas price, fee (wei) and block of an anchoring
        transaction, from the cached record or, failing that, the chain.
        """
        if tx_hash in self.costs and "gas_used" in self.costs[tx_hash]:
            return self.costs[tx_hash]
        receipt = self.w3.eth.get_transaction_receipt(tx_hash)
        tx = self.w3.eth.get_transaction(tx_hash)
        info = self._cost_from_receipt(receipt)
        info["calldata_bytes"] = (len(tx["input"]) - 2) // 2 if isinstance(tx["input"], str) \
            else len(tx["input"])
        self.costs[tx_hash] = {**self.costs.get(tx_hash, {}), **info}
        return self.costs[tx_hash]

    def verify_on_chain(self, tx_hash: str) -> Dict:
        """Check that the transaction succeeded and return the anchored digest."""
        try:
            receipt = self.w3.eth.get_transaction_receipt(tx_hash)
            tx = self.w3.eth.get_transaction(tx_hash)
            block = self.w3.eth.get_block(receipt["blockNumber"])
            return {
                "verified": receipt["status"] == 1,
                "spider_hash": self._extract_hash_from_tx(tx),
                "block_number": receipt["blockNumber"],
                "timestamp": block["timestamp"],
                "sender": tx["from"],
                "to": tx.get("to"),
            }
        except Exception as e:
            return {"verified": False, "error": str(e)}

    @property
    def address(self) -> Optional[str]:
        """Address of the anchoring account (None for a read-only adapter)."""
        if not self.private_key:
            return None
        return self.w3.eth.account.from_key(self.private_key).address

    def anchor_count(self, address: Optional[str] = None) -> int:
        """
        Number of transactions sent by `address` (default: the anchoring
        account), i.e. its nonce. If the account is used only for anchoring,
        this equals the number of anchors ever sent, so it can be compared
        with the number of recorded events to detect removed history.
        """
        addr = address or self.address
        if not addr:
            raise AdapterNotConfiguredError("No address to count anchors for.")
        return self.w3.eth.get_transaction_count(addr)

    def chain_info(self) -> Dict:
        """Network configuration for the reproducibility section of a paper."""
        w3 = self.w3
        info = {"chain_id": w3.eth.chain_id, "latest_block": w3.eth.block_number}
        try:
            info["client_version"] = w3.client_version
        except Exception:
            pass
        try:
            info["finalized_block"] = w3.eth.get_block("finalized")["number"]
        except Exception:
            info["finalized_block"] = None
        return info

    def get_anchored_hashes(self, chain_id: str, limit: int = 50) -> List[Dict]:
        """
        Not supported: plain EVM nodes cannot be queried by SpiderWeave chain
        id. Use verify_on_chain(tx_hash) with the hashes in the off-chain
        chain history, or an indexer / subgraph.
        """
        return []

    def _extract_hash_from_tx(self, tx) -> Optional[str]:
        """Recover the anchored digest from transaction input data."""
        try:
            raw = tx["input"]
            data = bytes.fromhex(raw[2:]) if isinstance(raw, str) else bytes(raw)
            if len(data) == 32:                          # compact encoding
                return data.hex()
            return json.loads(data.decode("utf-8")).get("hash")
        except Exception:
            return None

    def _simulate_tx_hash(self, spider_hash: str) -> str:
        data = f"{spider_hash}{time.time()}"
        return "0x" + hashlib.sha256(data.encode()).hexdigest()
