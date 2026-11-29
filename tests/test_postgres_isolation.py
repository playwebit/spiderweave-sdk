"""
Snapshot isolation for the closure computation (Reviewer 1, point 8).
Needs a PostgreSQL server: set SPIDERWEAVE_TEST_PG=postgresql://user:pw@host/db
"""
import os, pytest
URL = os.environ.get("SPIDERWEAVE_TEST_PG")
pytestmark = pytest.mark.skipif(not URL, reason="SPIDERWEAVE_TEST_PG not set")
sa = pytest.importorskip("sqlalchemy")
from spiderweave import DependencySpec, SQLRowSource, ric_commit, DeclaredEdge


@pytest.fixture
def pg():
    eng = sa.create_engine(URL)
    with eng.begin() as c:
        for t in ("audit", "sessions", "nfts", "wallets"): c.execute(sa.text(f"drop table if exists {t} cascade"))
        c.execute(sa.text("create table wallets(address text primary key, balance int)"))
        c.execute(sa.text("create table nfts(token_id text primary key, owner text references wallets(address))"))
        c.execute(sa.text("create table sessions(id int primary key, wallet text references wallets(address), token text)"))
        c.execute(sa.text("insert into wallets values('0xaaa',100)"))
        c.execute(sa.text("insert into nfts values('T1','0xaaa')"))
        c.execute(sa.text("insert into sessions values(1,'0xaaa','s1')"))
    spec = DependencySpec.from_sqlalchemy(eng, declared_edges=[
        DeclaredEdge.reverse_fk("wallets", "sessions", "wallet", "address")])
    yield eng, spec
    eng.dispose()


class RacingSource(SQLRowSource):
    """Commits a concurrent write from ANOTHER connection after the first fetch."""
    def __init__(self, *a, writer, **k): super().__init__(*a, **k); self.writer, self.n = writer, 0
    def fetch(self, ident):
        row = super().fetch(ident); self.n += 1
        if self.n == 1: self.writer()
        return row


def _race(pg, isolation):
    eng, spec = pg
    def writer():
        with eng.begin() as c:
            c.execute(sa.text("update wallets set balance=1 where address='0xaaa'"))
            c.execute(sa.text("update sessions set token='rotated' where id=1"))
    with RacingSource(eng, spec, isolation=isolation, writer=writer) as s:
        return ric_commit([("nfts", "T1")], spec, s, 1000)


def test_repeatable_read_gives_one_consistent_snapshot(pg):
    r = _race(pg, "REPEATABLE READ")
    # every member was read from the state BEFORE the concurrent commit
    assert r.snapshot[("wallets", "0xaaa")]["balance"] == 100
    assert r.snapshot[("sessions", 1)]["token"] == "s1"


def test_read_committed_can_mix_two_database_states(pg):
    r = _race(pg, "READ COMMITTED")
    bal = r.snapshot[("wallets", "0xaaa")]["balance"]; tok = r.snapshot[("sessions", 1)]["token"]
    assert (bal, tok) != (100, "s1"), "expected rows from the post-commit state under READ COMMITTED"
    # the nft row (read first) is old state, the wallet/session rows (read later) are new: an inconsistent view
    assert r.snapshot[("nfts", "T1")]["owner"] == "0xaaa"


def test_default_isolation_on_postgres_is_repeatable_read(pg):
    eng, spec = pg
    with SQLRowSource(eng, spec) as s:
        assert s._conn.execute(sa.text("show transaction_isolation")).scalar() == "repeatable read"
