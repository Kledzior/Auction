"""Zapytania do Cassandry. Nigdzie nie ma lightweight transactions (IF ...)."""

import statistics
import time
import uuid
from collections import namedtuple

from cassandra import ConsistencyLevel, DriverException
from cassandra.cluster import EXEC_PROFILE_DEFAULT, Cluster, ExecutionProfile, NoHostAvailable
from cassandra.policies import ConstantSpeculativeExecutionPolicy, DCAwareRoundRobinPolicy
from cassandra.util import unix_time_from_uuid1

Auction = namedtuple("Auction", "id name start_price step timeout created_at")
# Aktualny stan licytacji. bid_id jest tylko w wersji poprawionej.
State = namedtuple("State", "price leader bid_at bid_id")

KEYSPACE = "aukcje"

SCHEMA = [
    # Opis aukcji, nie zmienia się po utworzeniu.
    """CREATE TABLE IF NOT EXISTS auctions (
        auction_id uuid PRIMARY KEY,
        name text, start_price int, step int, timeout double, created_at double)""",
    # Wersja naiwna: jeden wiersz na aukcję, każda oferta go NADPISUJE.
    """CREATE TABLE IF NOT EXISTS auction_state (
        auction_id uuid PRIMARY KEY,
        price int, leader text, bid_at double)""",
    # Wersja poprawiona: każda oferta to NOWY wiersz, nic się nie nadpisuje.
    # Sortowanie sprawia, że pierwszy wiersz to zawsze zwycięska oferta:
    # najwyższa kwota, a przy remisie wcześniejszy bid_id (timeuuid).
    """CREATE TABLE IF NOT EXISTS bids (
        auction_id uuid, amount int, bid_id timeuuid, user_name text,
        PRIMARY KEY (auction_id, amount, bid_id))
        WITH CLUSTERING ORDER BY (amount DESC, bid_id ASC)""",
    # Lista aukcji dla konsoli i GUI, od najnowszej. Te same dane co w auctions, bo
    # tabele robimy pod zapytania. Partycja to jeden dzień, żeby nie rosła bez końca.
    """CREATE TABLE IF NOT EXISTS auctions_by_day (
        day text, created_at double, auction_id uuid,
        name text, start_price int, step int, timeout double,
        PRIMARY KEY (day, created_at, auction_id))
        WITH CLUSTERING ORDER BY (created_at DESC, auction_id ASC)""",
]


def _day(timestamp):
    return time.strftime("%Y-%m-%d", time.gmtime(timestamp))


def _bid_state(row):
    return State(row.amount, row.user_name, unix_time_from_uuid1(row.bid_id), row.bid_id)


class CassandraStore:
    def __init__(self, hosts, replication_factor):
        # QUORUM przy zapisie i odczycie: odczyt widzi każdy potwierdzony zapis.
        profile = ExecutionProfile(
            consistency_level=ConsistencyLevel.QUORUM,
            # Węzły po kolei. TokenAwarePolicy pytałaby w danej aukcji zawsze najpierw ten
            # sam węzeł i gdyby milczał, wszystkie oferty w tej aukcji by się spóźniały.
            load_balancing_policy=DCAwareRoundRobinPolicy("datacenter1"),
            request_timeout=15,
            # Gdy węzeł milczy 100 ms, pytamy równolegle następny. Bez tego jeden
            # zawieszony węzeł zatrzymuje wszystkie wątki.
            speculative_execution_policy=ConstantSpeculativeExecutionPolicy(0.1, 2),
        )
        self._cluster = Cluster(hosts, execution_profiles={EXEC_PROFILE_DEFAULT: profile})
        self._session = self._cluster.connect()
        self._session.execute(
            f"CREATE KEYSPACE IF NOT EXISTS {KEYSPACE} WITH replication = "
            f"{{'class': 'SimpleStrategy', 'replication_factor': {int(replication_factor)}}}")
        self._session.set_keyspace(KEYSPACE)
        for table in SCHEMA:
            self._session.execute(table)

        prepare = self._session.prepare
        self._insert_auction = prepare(
            "INSERT INTO auctions (auction_id, name, start_price, step, timeout, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)")
        self._select_state = prepare(
            "SELECT price, leader, bid_at FROM auction_state WHERE auction_id = ?")
        self._update_state = prepare(
            "UPDATE auction_state SET price = ?, leader = ?, bid_at = ? WHERE auction_id = ?")
        self._select_top = prepare(
            "SELECT amount, bid_id, user_name FROM bids WHERE auction_id = ? LIMIT 1")
        self._insert_bid = prepare(
            "INSERT INTO bids (auction_id, amount, bid_id, user_name) VALUES (?, ?, ?, ?)")
        self._delete_bid = prepare(
            "DELETE FROM bids WHERE auction_id = ? AND amount = ? AND bid_id = ?")
        self._select_auction = prepare(
            "SELECT auction_id, name, start_price, step, timeout, created_at "
            "FROM auctions WHERE auction_id = ?")
        self._insert_listed = prepare(
            "INSERT INTO auctions_by_day "
            "(auction_id, name, start_price, step, timeout, created_at, day) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)")
        self._select_listed = prepare(
            "SELECT auction_id, name, start_price, step, timeout, created_at "
            "FROM auctions_by_day WHERE day = ? LIMIT ?")
        self._select_bids = prepare(
            "SELECT amount, bid_id, user_name FROM bids WHERE auction_id = ? LIMIT ?")
        # Powtórzenie żadnego z tych zapytań niczego nie psuje. Sterownik musi
        # o tym wiedzieć, inaczej nie wyśle ich do drugiego węzła.
        for statement in (self._insert_auction, self._select_state, self._update_state,
                          self._select_top, self._insert_bid, self._delete_bid,
                          self._select_auction, self._insert_listed, self._select_listed,
                          self._select_bids):
            statement.is_idempotent = True

        self._clock_offset = self._measure_clock()
        self.last_round = None  # runda, której aukcję ten proces już zapisał (common.py)

    def close(self):
        self._cluster.shutdown()

    # --- wspólny zegar ---

    def _measure_clock(self):
        """Mediana zegarów węzłów względem naszego. Jeden zły zegar nie zaszkodzi."""
        offsets = []
        for host in self._cluster.metadata.all_hosts():
            try:
                start = time.monotonic()
                row = self._session.execute("SELECT now() AS t FROM system.local",
                                            host=host, timeout=2).one()
                middle = (start + time.monotonic()) / 2
                offsets.append(unix_time_from_uuid1(row.t) - middle)
            except (DriverException, NoHostAvailable):
                pass  # węzeł nie działa, pytamy pozostałe
        if not offsets:
            raise RuntimeError("Żaden węzeł nie podał czasu")
        return statistics.median(offsets)

    def now(self):
        """Czas bazy. monotonic() nie reaguje na zmianę daty na tym komputerze."""
        return time.monotonic() + self._clock_offset

    # --- aukcje ---

    def create_auction(self, name, start_price, step, timeout):
        """Dla stress testu: aukcji nie ma na liście w konsoli i GUI."""
        auction = Auction(uuid.uuid4(), name, start_price, step, timeout, self.now())
        self._session.execute(self._insert_auction, auction)
        return auction

    def publish_auction(self, auction):
        """Zapisuje gotową aukcję i pokazuje ją na liście."""
        self._session.execute(self._insert_auction, auction)
        self._session.execute(self._insert_listed, (*auction, _day(auction.created_at)))

    def get_auction(self, auction_id):
        row = self._session.execute(self._select_auction, (auction_id,)).one()
        return Auction(*row) if row else None

    def list_auctions(self, limit=60):
        """Najnowsze aukcje z dziś i wczoraj. 60 to pół godziny, bo nowa jest co 30 s."""
        auctions = []
        for day in (_day(self.now()), _day(self.now() - 86400)):
            auctions += [Auction(*row) for row in
                         self._session.execute(self._select_listed, (day, limit))]
        return auctions[:limit]

    def nodes(self):
        """Węzły klastra i to, czy sterownik uważa je za działające."""
        return sorted((host.address, bool(host.is_up))
                      for host in self._cluster.metadata.all_hosts())

    # --- wersja naiwna ---

    def read_state(self, auction):
        row = self._session.execute(self._select_state, (auction.id,)).one()
        return State(row.price, row.leader, row.bid_at, None) if row else None

    def overwrite_state(self, auction, price, user):
        self._session.execute(self._update_state, (price, user, self.now(), auction.id))

    # --- wersja poprawiona ---

    def read_top_bid(self, auction):
        row = self._session.execute(self._select_top, (auction.id,)).one()
        return _bid_state(row) if row else None

    def read_bids(self, auction, limit=10):
        """Najwyższe oferty, od zwycięskiej w dół."""
        return [_bid_state(row) for row in
                self._session.execute(self._select_bids, (auction.id, limit))]

    def insert_bid(self, auction, amount, bid_id, user):
        self._session.execute(self._insert_bid, (auction.id, amount, bid_id, user))

    def delete_bid(self, auction, amount, bid_id):
        self._session.execute(self._delete_bid, (auction.id, amount, bid_id))
