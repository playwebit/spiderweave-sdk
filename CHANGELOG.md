# Changelog

## 1.1.1

### Added (authenticating the anchor)
- `verify_ric_on_chain` now checks WHO sent the anchoring transaction.
  Before, it only checked that a transaction carried the right 32 bytes, so an
  attacker who rewrote the history could anchor forged commitments from their
  own account and pass the check. New statuses: `untrusted_sender`,
  `late_anchor`, `early_anchor`; the result reports `sender_checked`.
- `SpiderWeave(trusted_senders=[...])`; the adapter's own anchoring address is
  trusted by default. A verification-only deployment must pass the anchoring
  account explicitly.
- `verify_all_on_chain(chain_id)`: checks every recorded event (content,
  sender, timing) against the blockchain.
- `verify_chain_completeness()` and `EVMAdapter.anchor_count()`: compares the
  number of recorded events with the number of anchors the account has sent, to
  expose removed history (advisory; the account must be used only for anchoring).
- `EVMAdapter.verify_on_chain` returns `sender`; `EVMAdapter.address`.
- `ric_commit` reads each closure row once (the closure and the snapshot share the fetched rows).
- `examples/benchmark_ric.py`: reproduces the paper's latency, throughput and chain-verification benchmarks.
- `examples/forgery_eval.py`: what an insider with full knowledge must change
  to hide the modification of one covered row, under three verifier models.


## 1.1.0

### Fixed
- `SpiderWeave.create_spider_hash`, `create_and_anchor` and `verify` raised
  `AttributeError` (`SpiderHashEngine.calculate_spider_hash` did not exist).
- `detect_tamper()` reported tampering on a clean chain: events did not store
  `previous_hash`, and the verifier assumed oldest-first order. Events now
  store `previous_hash` (inside `metadata`, no schema change) and the verifier
  sorts by timestamp.
- A primary key of `0` (or any falsy value) was treated as a missing row.
- `sanitize_table_name()` was never applied; SQL identifiers built from table
  and column names are now validated in `PostgresAdapter`.
- `EVMAdapter` used `signed.rawTransaction` (removed in current
  web3/eth-account), returned a fabricated transaction hash when no private
  key was set, and used a fixed gas limit. It now supports web3 v6-v8,
  EIP-1559 fees, estimates gas, refuses to fake transactions unless
  `simulate=True`, and records gas / fee / latency per anchor (`get_cost`).

### Added
- `spiderweave.ric`: Relational Integrity Closure and `RICCommit`
  (paper Definitions 4.2-4.5, Algorithm 1): dependency specification
  (foreign keys, declared edges incl. reverse foreign keys, exclusion
  predicate), worklist least-fixed-point closure (cycles, NULL references,
  absent rows), canonical-JSON member hashes bound to table and key,
  single-snapshot row sources (`SQLRowSource` uses REPEATABLE READ on
  PostgreSQL), schema reflection, snapshot verification, member diffs.
- `SpiderWeave.create_and_anchor_ric`, `record_ric_event`, `verify_ric_live`,
  `verify_ric_snapshot`; `BlockchainAnchorError` and `ChainRecordError`
  with defined recovery semantics.
- `EVMAdapter(encoding="compact")` anchors the raw 32-byte digest;
  `chain_info()` reports network configuration.
- Tests (`tests/`), including PostgreSQL isolation tests and an in-process EVM.
- `examples/sepolia_anchor_demo.py`.

- `DependencySpec.ignore_columns` (frequently changing columns are not committed),
  `SpiderWeave.verify_ric_on_chain` (confirmed / mismatch / unconfirmed),
  `SpiderWeave.anchor_ric_result` (retry the original event-time commitment),
  idempotent `record_ric_event` (safe retry after a partial chain-history write).
- `examples/robustness_eval.py` and `results/robustness_results.json`
  (structural cases, legitimate updates, concurrency, failure recovery, stale
  observation, chain tampering; PostgreSQL 16.15, n = 200, seed 42).

### Compatibility
- The v1.0 per-table API is kept as the legacy mode. Its hash now also binds
  the timestamp and anchor data, so v1.0 hashes are not reproduced.
- With SQLAlchemy >= 2.1 use `postgresql+psycopg2://` URLs (the bare
  `postgresql://` scheme now selects psycopg3).
