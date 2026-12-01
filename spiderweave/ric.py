"""
ric.py
------
Relational Integrity Closure (RIC) and RICCommit — SpiderWeave SDK

Implements the event-scoped commitment described in the paper:

    Definition 4.2  row identifiers   iota = (table, primary_key_value)
    Definition 4.3  closure           least fixed point of the successor
                                      operator under a dependency spec
                                      D = (F, B, chi)
    Definition 4.4  member hash       H(iota, r) = SHA-256(canonical_json(
                                      {"table": T, "key": v, "row": r}))
                                      r is null for an absent row
    Definition 4.5  RICCommit         SHA-256( H1 | ... | Hm | Hc(C_prev) |
                                      Hc(C_token) | tau )

    F    foreign-key constraints (followed from referencing row to the
         referenced row; NULL foreign keys are skipped)
    B    declared dependency edges, e.g. reverse foreign keys (parent ->
         children), join tables, soft references, JSON-column references
    chi  exclusion predicate: identifiers that are reachable but do NOT
         belong to the event's integrity boundary

The closure is complete only relative to the dependency specification.
Foreign-key reachability is NOT assumed to equal semantic relevance.

No external dependencies except SQLAlchemy for the optional SQL row source.
"""

import hashlib
import json
from dataclasses import dataclass, field
from typing import (
    Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
)

Ident = Tuple[str, Any]          # (table, primary_key_value)
Row = Optional[Dict[str, Any]]   # None  <=>  the row is absent (bottom)


# ── Canonical encoding ───────────────────────────────────────

def canonical_json(obj: Any) -> str:
    """Deterministic UTF-8 JSON: sorted keys, no extraneous whitespace."""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, default=str
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def member_hash(ident: Ident, row: Row) -> str:
    """Definition 4.4. An absent row is hashed as an explicit null."""
    table, key = ident
    return _sha256(canonical_json({"table": table, "key": key, "row": row}))


def _sort_key(ident: Ident):
    table, key = ident
    return (table, str(key), type(key).__name__)


# ── Dependency specification ─────────────────────────────────

@dataclass(frozen=True)
class ForeignKey:
    """table.column references ref_table's primary key."""
    table: str
    column: str
    ref_table: str


@dataclass(frozen=True)
class DeclaredEdge:
    """
    A developer-declared dependency edge (set B).

    resolver(row, source) -> iterable of identifiers reached from `row`
    of `table`. `source` is the RowSource of the same snapshot, so the
    resolver can look up child rows (reverse foreign keys).
    """
    table: str
    resolver: Callable[[Dict[str, Any], "RowSource"], Iterable[Ident]]
    name: str = ""

    @staticmethod
    def reverse_fk(parent_table: str, child_table: str,
                   child_column: str, parent_key_column: str) -> "DeclaredEdge":
        """
        Follow a foreign key backwards: from a parent row to every child
        row whose `child_column` equals the parent's `parent_key_column`.
        Example: wallet -> the sessions that reference that wallet.
        """
        def _resolve(row, source):
            return [(child_table, pk) for pk in
                    source.find(child_table, child_column, row[parent_key_column])]
        return DeclaredEdge(parent_table, _resolve,
                            f"{child_table}.{child_column}->{parent_table}")


@dataclass
class DependencySpec:
    """D = (F, B, chi) plus the primary-key column of every table."""
    primary_keys: Dict[str, str]
    foreign_keys: List[ForeignKey] = field(default_factory=list)
    declared_edges: List[DeclaredEdge] = field(default_factory=list)
    exclude: Callable[[Ident], bool] = lambda ident: False
    # Frequently changing columns that are NOT part of the committed state,
    # e.g. {"sessions": ["last_seen", "token"]}. They are removed from the
    # row before hashing and before it is stored in the snapshot. Edges are
    # still followed from the full row, so an ignored column that carries a
    # reference keeps working as a dependency.
    ignore_columns: Dict[str, Iterable[str]] = field(default_factory=dict)

    def project(self, ident: Ident, row: Row) -> Row:
        """Committed view of a row: the row without its ignored columns."""
        if row is None:
            return None
        drop = set(self.ignore_columns.get(ident[0], ()))
        return {k: v for k, v in row.items() if k not in drop} if drop else row

    def successors(self, ident: Ident, row: Dict[str, Any],
                   source: "RowSource") -> Set[Ident]:
        out: Set[Ident] = set()
        table = ident[0]
        for fk in self.foreign_keys:
            if fk.table == table:
                value = row.get(fk.column)
                if value is not None:              # NULL reference: no edge
                    out.add((fk.ref_table, value))
        for edge in self.declared_edges:
            if edge.table == table:
                out.update(edge.resolver(row, source))
        return out

    @classmethod
    def from_sqlalchemy(cls, engine, tables: Optional[List[str]] = None,
                        declared_edges: Optional[List[DeclaredEdge]] = None,
                        exclude: Optional[Callable[[Ident], bool]] = None,
                        ignore_columns: Optional[Dict[str, Iterable[str]]] = None
                        ) -> "DependencySpec":
        """
        Reflect primary keys and foreign keys from a live database.
        Only single-column primary keys / foreign keys are supported;
        composite keys must be declared through DeclaredEdge.
        """
        from sqlalchemy import inspect
        insp = inspect(engine)
        names = tables or insp.get_table_names()
        pks, fks = {}, []
        for t in names:
            cols = insp.get_pk_constraint(t).get("constrained_columns", [])
            if len(cols) == 1:
                pks[t] = cols[0]
            for fk in insp.get_foreign_keys(t):
                if (len(fk["constrained_columns"]) == 1
                        and fk["referred_table"] in names):
                    fks.append(ForeignKey(t, fk["constrained_columns"][0],
                                          fk["referred_table"]))
        return cls(pks, fks, list(declared_edges or []),
                   exclude or (lambda ident: False),
                   dict(ignore_columns or {}))


# ── Row sources (one consistent snapshot) ────────────────────

class RowSource:
    """Reads rows from ONE consistent database snapshot."""

    def fetch(self, ident: Ident) -> Row:           # rho_D
        raise NotImplementedError

    def find(self, table: str, column: str, value: Any) -> List[Any]:
        """Primary keys of rows in `table` where column == value."""
        raise NotImplementedError

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class InMemoryRowSource(RowSource):
    """tables = {table: {pk: row_dict}}; copies rows on read (snapshot-safe)."""

    def __init__(self, tables: Dict[str, Dict[Any, Dict[str, Any]]],
                 primary_keys: Optional[Dict[str, str]] = None):
        import copy
        self._t = copy.deepcopy(tables)

    def fetch(self, ident):
        table, key = ident
        row = self._t.get(table, {}).get(key)
        return None if row is None else dict(row)

    def find(self, table, column, value):
        return [pk for pk, r in self._t.get(table, {}).items()
                if r.get(column) == value]


class SQLRowSource(RowSource):
    """
    SQLAlchemy row source that reads inside ONE transaction.

    Use as a context manager. On PostgreSQL the transaction is
    REPEATABLE READ (a stable snapshot for the whole closure
    computation); on other databases the engine's default isolation
    applies and the caller is responsible for choosing an adequate level.
    """

    def __init__(self, engine, spec: DependencySpec, isolation: Optional[str] = None):
        self.engine, self.spec, self.isolation = engine, spec, isolation
        self._conn = None

    def __enter__(self):
        from sqlalchemy import text
        self._text = text
        conn = self.engine.connect()
        iso = self.isolation
        if iso is None and self.engine.dialect.name.startswith("postgres"):
            iso = "REPEATABLE READ"
        if iso:
            conn = conn.execution_options(isolation_level=iso)
        self._conn = conn
        self._conn.begin()
        return self

    def __exit__(self, *exc):
        if self._conn is not None:
            self._conn.rollback()      # read-only: nothing to commit
            self._conn.close()
            self._conn = None
        return False

    @staticmethod
    def _ident(name: str) -> str:
        from spiderweave.utils import sanitize_table_name
        return sanitize_table_name(name)

    def fetch(self, ident):
        table, key = ident
        pk = self.spec.primary_keys[table]
        res = self._conn.execute(
            self._text(f"SELECT * FROM {self._ident(table)} "
                       f"WHERE {self._ident(pk)} = :v"), {"v": key})
        row = res.mappings().first()
        return None if row is None else dict(row)

    def find(self, table, column, value):
        pk = self.spec.primary_keys[table]
        res = self._conn.execute(
            self._text(f"SELECT {self._ident(pk)} FROM {self._ident(table)} "
                       f"WHERE {self._ident(column)} = :v"), {"v": value})
        return [r[0] for r in res.fetchall()]


# ── Closure, hashes, commitment ──────────────────────────────

def compute_closure(anchors: Iterable[Ident], spec: DependencySpec,
                    source: RowSource) -> Set[Ident]:
    """
    Algorithm 1, Step 1: least fixed point by worklist iteration.

    Cycles terminate because an identifier is expanded only once.
    A committed identifier whose row is absent stays in the closure
    (it is hashed as null) and has no successors. Excluded identifiers
    (chi = 1) are never added as successors; anchors are always kept.
    """
    closure: Set[Ident] = set()
    work: List[Ident] = list(anchors)
    while work:
        ident = work.pop()
        if ident in closure:
            continue
        closure.add(ident)
        row = source.fetch(ident)
        if row is None:
            continue
        for nxt in spec.successors(ident, row, source):
            if nxt not in closure and not spec.exclude(nxt):
                work.append(nxt)
    return closure


@dataclass
class RICResult:
    commit: str                                   # 64-hex (32-byte) digest
    members: List[Ident]                          # sorted closure
    member_hashes: Dict[Ident, str]
    snapshot: Dict[Ident, Row]                    # rows as committed
    timestamp: int
    prev_global: str
    prev_token: str

    @property
    def closure_size(self) -> int:
        return len(self.members)

    def serializable_snapshot(self) -> str:
        """Immutable snapshot of the committed rows as canonical JSON."""
        return canonical_json([
            {"table": t, "key": k, "row": self.snapshot[(t, k)]}
            for (t, k) in self.members
        ])


def commit_from_hashes(members: List[Ident], hashes: Dict[Ident, str],
                       prev_global: str, prev_token: str, timestamp: int) -> str:
    """Definition 4.5 / Equation 2."""
    parts = [hashes[m] for m in members]
    parts.append(_sha256(prev_global))           # Hc(C_prev)
    parts.append(_sha256(prev_token))            # Hc(C_token)
    parts.append(str(int(timestamp)))
    return _sha256("|".join(parts))


class _CachedSource(RowSource):
    """Reads each row once per commitment (closure and snapshot share the rows)."""

    def __init__(self, source: RowSource):
        self._s, self._c = source, {}

    def fetch(self, ident):
        if ident not in self._c:
            self._c[ident] = self._s.fetch(ident)
        return self._c[ident]

    def find(self, table, column, value):
        return self._s.find(table, column, value)


def ric_commit(anchors: Iterable[Ident], spec: DependencySpec,
               source: RowSource, timestamp: int,
               prev_global: str = "0" * 64,
               prev_token: str = "0" * 64) -> RICResult:
    """Algorithm 1, Steps 1-4 over one snapshot."""
    source = _CachedSource(source)
    closure = compute_closure(anchors, spec, source)
    members = sorted(closure, key=_sort_key)
    snapshot = {m: spec.project(m, source.fetch(m)) for m in members}  # same snapshot
    hashes = {m: member_hash(m, snapshot[m]) for m in members}
    commit = commit_from_hashes(members, hashes, prev_global, prev_token, timestamp)
    return RICResult(commit, members, hashes, snapshot, int(timestamp),
                     prev_global, prev_token)


def verify_snapshot(commit: str, snapshot_json: str, timestamp: int,
                    prev_global: str, prev_token: str) -> bool:
    """
    Verify a STORED immutable snapshot against an anchored commitment.
    This is unaffected by legitimate later updates to live rows; it
    detects tampering with the stored snapshot itself.
    """
    entries = json.loads(snapshot_json)
    members = sorted(((e["table"], e["key"]) for e in entries), key=_sort_key)
    rows = {(e["table"], e["key"]): e["row"] for e in entries}
    hashes = {m: member_hash(m, rows[m]) for m in members}
    return commit_from_hashes(members, hashes, prev_global, prev_token,
                              timestamp) == commit


def diff_members(old: Dict[Ident, str], new: Dict[Ident, str]) -> Dict[str, List[Ident]]:
    """Which closure members changed, appeared, or disappeared."""
    return {
        "changed": sorted((m for m in old if m in new and old[m] != new[m]), key=_sort_key),
        "removed": sorted((m for m in old if m not in new), key=_sort_key),
        "added":   sorted((m for m in new if m not in old), key=_sort_key),
    }
