"""
exceptions.py
-------------
SpiderWeave SDK — Custom Exceptions

Clean, descriptive errors so developers know exactly
what went wrong and where.
"""


class SpiderWeaveError(Exception):
    """Base exception for all SpiderWeave errors."""
    pass


class TamperDetectedError(SpiderWeaveError):
    """
    Raised when tampering is detected in a SpiderWeave chain.

    This means one or more database rows have been modified
    after the Spider Hash was anchored on-chain.
    """
    def __init__(self, chain_id: str, broken_at=None, broken_hash=None):
        self.chain_id = chain_id
        self.broken_at = broken_at
        self.broken_hash = broken_hash
        super().__init__(
            f"Tamper detected in chain '{chain_id}'. "
            f"Chain broken at event index {broken_at}. "
            f"Compromised hash: {broken_hash}"
        )


class ChainBrokenError(SpiderWeaveError):
    """
    Raised when the Spider Hash chain sequence is broken.

    This means events are missing or have been reordered
    in the chain history.
    """
    def __init__(self, chain_id: str, expected_hash: str, found_hash: str):
        self.chain_id = chain_id
        self.expected_hash = expected_hash
        self.found_hash = found_hash
        super().__init__(
            f"Chain sequence broken for '{chain_id}'. "
            f"Expected previous hash: {expected_hash[:16]}... "
            f"Found: {found_hash[:16]}..."
        )


class AdapterNotConfiguredError(SpiderWeaveError):
    """
    Raised when a required adapter is missing.

    e.g. calling anchor() without a blockchain adapter,
    or calling create_spider_hash() without registering any tables.
    """
    pass


class InvalidHashError(SpiderWeaveError):
    """
    Raised when a hash value is invalid or malformed.
    """
    def __init__(self, hash_value: str):
        super().__init__(
            f"Invalid hash value: '{hash_value}'. "
            f"Expected 64-character hex string."
        )


class TableNotRegisteredError(SpiderWeaveError):
    """
    Raised when trying to use a table that hasn't been registered.
    """
    def __init__(self, table_name: str):
        super().__init__(
            f"Table '{table_name}' is not registered. "
            f"Call register_table('{table_name}') first."
        )


class BlockchainAnchorError(SpiderWeaveError):
    """
    Raised when anchoring a commitment on the blockchain fails.
    Nothing has been recorded in the chain history, so the event can
    simply be retried with the same commitment.
    """
    def __init__(self, commit: str, cause: Exception):
        self.commit = commit
        self.cause = cause
        super().__init__(
            f"Anchoring commitment {commit[:16]}... failed: "
            f"{type(cause).__name__}: {cause}. No chain event was recorded."
        )


class ChainRecordError(SpiderWeaveError):
    """
    Raised when the commitment WAS anchored on-chain but recording it in
    the off-chain chain history failed. The caller must retry
    SpiderWeave.record_ric_event() with the exception's tx_hash; the
    anchor must NOT be repeated.
    """
    def __init__(self, commit: str, tx_hash: str, cause: Exception):
        self.commit = commit
        self.tx_hash = tx_hash
        self.cause = cause
        super().__init__(
            f"Commitment {commit[:16]}... is anchored (tx {tx_hash}) but "
            f"recording it failed: {type(cause).__name__}: {cause}. "
            f"Retry record_ric_event(); do not anchor again."
        )
