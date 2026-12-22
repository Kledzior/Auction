"""Testy logiki bez Cassandry: python -m unittest -v

MemoryStore to atrapa bazy z losowym opóźnieniem i zacięciami. Służy tylko do testów,
wyniki do opisu projektu trzeba zmierzyć na prawdziwej Cassandrze.
"""

import contextlib
import io
import json
import random
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace

from cassandra import OperationTimedOut, WriteTimeout
from cassandra.util import uuid_from_time

from analyze import MODES, analyze, read_csv, summarize
from bidding import (ACCEPTED, ENDED, LEADING, TOO_LOW, UNCERTAIN, WITHDRAWN, checked_bid, is_over,
                     naive_bid)
from common import CLOSED, ROUND, describe, describe_all, place_bid
from gui import make_server
from konsola import Console
from store import Auction, CassandraStore, State, unix_time_from_uuid1
from stress import parse_args, run_mode


class MemoryStore:
    def __init__(self, latency=0.004):
        self.latency = latency
        self.state, self.bids, self.auctions = {}, {}, {}
        self.lock = threading.Lock()
        self.last_round = None

    def now(self):
        return time.time()

    def _network(self):
        delay = random.uniform(0, self.latency)
        if random.random() < 0.05:  # co jakiś czas sieć się zacina
            delay *= 5
        time.sleep(delay)

    def create_auction(self, name, start_price, step, timeout):
        auction = Auction(uuid.uuid4(), name, start_price, step, timeout, time.time())
        self.publish_auction(auction)
        return auction

    def publish_auction(self, auction):  # upsert, tak jak INSERT w Cassandrze
        self.auctions[auction.id] = auction
        self.bids.setdefault(auction.id, [])

    def get_auction(self, auction_id):
        return self.auctions.get(auction_id)

    def list_auctions(self):
        return sorted(self.auctions.values(), key=lambda auction: -auction.created_at)

    def nodes(self):
        return [("atrapa", True)]

    def read_bids(self, auction, limit=10):
        with self.lock:
            bids = sorted(self.bids[auction.id], key=lambda bid: (-bid[0], bid[1].time))
        return [State(amount, user, unix_time_from_uuid1(bid_id), bid_id)
                for amount, bid_id, user in bids[:limit]]

    def read_state(self, auction):
        self._network()
        state = self.state.get(auction.id)
        self._network()
        return state

    def overwrite_state(self, auction, price, user):
        self._network()
        self.state[auction.id] = State(price, user, time.time(), None)
        self._network()

    def read_top_bid(self, auction):
        self._network()
        with self.lock:
            top = min(self.bids[auction.id], default=None,
                      key=lambda bid: (-bid[0], bid[1].time))
        self._network()
        return State(top[0], top[2], unix_time_from_uuid1(top[1]), top[1]) if top else None

    def insert_bid(self, auction, amount, bid_id, user):
        self._network()
        with self.lock:
            if (amount, bid_id, user) not in self.bids[auction.id]:  # upsert
                self.bids[auction.id].append((amount, bid_id, user))
        self._network()

    def delete_bid(self, auction, amount, bid_id):
        self._network()
        with self.lock:
            self.bids[auction.id] = [bid for bid in self.bids[auction.id] if bid[1] != bid_id]
        self._network()


class AppTest(unittest.TestCase):
    """Konsola i GUI na atrapie bazy."""

    def setUp(self):
        self.store = MemoryStore(0)

    def test_konkretna_kwota(self):
        auction = self.store.create_auction("Mustang", 1000, 100, 60)
        self.assertEqual(place_bid(self.store, auction, "Ala", "1000")[0], ACCEPTED)
        self.assertEqual(place_bid(self.store, auction, "Jan", 1099)[0], TOO_LOW)
        self.assertEqual(place_bid(self.store, auction, "Jan", 1100)[0], ACCEPTED)
        self.assertEqual(self.store.read_top_bid(auction).price, 1100)
        for user, amount in (("", 1200), ("Ala", "duzo"), ("Ala", -5), ("Ala", 3_000_000_000)):
            with self.assertRaises(ValueError):
                place_bid(self.store, auction, user, amount)

    def test_stan_aukcji(self):
        auction = self.store.create_auction("Mustang", 1000, 100, 5)
        self.assertEqual(describe(self.store, auction)["status"], "trwa")
        for seconds, status in ((5.1, "rozstrzyganie"), (5.3, "koniec")):
            old = auction._replace(created_at=auction.created_at - seconds)
            self.assertEqual(describe(self.store, old)["status"], status)

    def test_konsola(self):
        self.store.now = lambda: 100 * ROUND
        ala, jan = Console(self.store, "Ala"), Console(self.store, "Jan")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            ala.run("lista")
            jan.run("lista")
            auction = self.store.list_auctions()[0]
            # Pojawia się nowa aukcja, ale numer 1 ma dalej wskazywać tę z wyświetlonej listy.
            self.store.now = lambda: 101 * ROUND
            describe_all(self.store)
            low, high = auction.start_price, auction.start_price + 3 * auction.step
            for console, line in ((ala, "licytuj 1"), (jan, f"licytuj 1 {high}"),
                                  (ala, f"licytuj 1 {low}"),
                                  (ala, "historia 1"), (ala, "licytuj 9"), (ala, "bzdura")):
                self.assertTrue(console.run(line))
            self.assertFalse(ala.run("koniec"))
        self.assertEqual(self.store.read_top_bid(auction).price, high)
        for text in (f"Prowadzisz z ofertą {low}", f"Prowadzisz z ofertą {high}",
                     f"{low} to za mało",
                     "Podaj numer aukcji", "Nie znam tego polecenia"):
            self.assertIn(text, output.getvalue())

    def test_gui(self):
        server = make_server(self.store, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def call(path, data=None, content_type="application/json"):
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}{path}",
                json.dumps(data).encode() if data is not None else None,
                {"Content-Type": content_type})
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status, response.read()
            except urllib.error.HTTPError as error:
                with error:
                    return error.code, error.read()

        self.assertIn("Aukcje w Cassandrze", call("/")[1].decode())
        self.store.now = lambda: 100 * ROUND + 10
        state = json.loads(call("/api/state")[1])
        self.assertEqual((len(state["auctions"]), state["next"]), (1, ROUND - 10))
        auction, amount = state["auctions"][0]["id"], state["auctions"][0]["minimum"]
        bid = {"auction": auction, "user": "Ala", "amount": amount}
        self.assertEqual(json.loads(call("/api/bid", bid)[1])["decision"], ACCEPTED)
        state = json.loads(call("/api/state")[1])["auctions"][0]
        self.assertEqual((state["price"], state["leader"]), (amount, "Ala"))
        self.assertEqual(json.loads(call(f"/api/bids/{auction}")[1])[0]["user"], "Ala")
        self.assertEqual(call("/api/bid", {**bid, "amount": "duzo"})[0], 400)
        self.assertEqual(call("/api/auctions", {})[0], 404)
        self.assertEqual(call("/api/bids/zle-id")[0], 400)
        self.assertEqual(call("/api/bid", bid, "text/plain")[0], 415)
        self.assertEqual(call("/nie-ma")[0], 404)


class RoundTest(unittest.TestCase):
    """Losowanie aukcji: jedna na rundę, niezależnie od liczby kopii programu."""

    def copy(self, now, other=None):
        """Osobny proces z własnym zegarem. other: kopia, z którą dzieli bazę."""
        store = MemoryStore(0)
        store.now = lambda: now
        if other:
            store.auctions, store.bids = other.auctions, other.bids
        return store

    def test_dwie_kopie_tworza_te_sama_aukcje(self):
        first = self.copy(100 * ROUND + 1)
        second = self.copy(100 * ROUND + 25)  # ta sama runda, osobna baza
        describe_all(first)
        describe_all(second)
        self.assertEqual(first.auctions, second.auctions)  # to samo id, auto i czas
        third = self.copy(100 * ROUND + 9, first)  # ta sama runda i ta sama baza
        self.assertEqual(len(describe_all(third)), 1)

    def test_kolejna_runda(self):
        store = self.copy(100 * ROUND)
        for now, count in ((100, 1), (100.9, 1), (101, 2), (110, 3)):  # bez rund 102-109
            store.now = lambda: now * ROUND
            describe_all(store)
            self.assertEqual(len(store.auctions), count)
        self.assertEqual(store.list_auctions()[0].created_at, 110 * ROUND)

    def test_blad_zapisu_nie_gubi_rundy(self):
        store = self.copy(100 * ROUND)
        publish = store.publish_auction

        def broken(auction):
            publish(auction)  # pierwsza tabela zapisana, druga nie
            raise WriteTimeout("test", write_type=0)

        store.publish_auction = broken
        with self.assertRaises(WriteTimeout):
            describe_all(store)
        self.assertIsNone(store.last_round)
        store.publish_auction = publish
        self.assertEqual(len(describe_all(store)), 1)
        self.assertEqual(store.last_round, 100)

    def test_lista_trwajacych_i_ostatnio_zakonczonych(self):
        store = self.copy(0)
        for number in range(100, 121):
            store.now = lambda: number * ROUND
            describe_all(store)
            place_bid(store, store.list_auctions()[-1], f"u{number}", 100_000 * number)
        auctions = describe_all(store)
        status = [auction["status"] for auction in auctions]
        # Trwa najstarsza (ciągle licytowana) i trzy najnowsze.
        self.assertEqual(status, ["trwa"] * 4 + ["koniec"] * CLOSED)
        self.assertEqual(auctions[3]["leader"], "u120")
        ends = [auction["end"] for auction in auctions[4:]]
        self.assertEqual(ends, [number * ROUND for number in range(119, 114, -1)])


def request(start, end, user, amount, decision="przyjeta"):
    return {"start": start, "end": end, "auction": "a", "user": user,
            "amount": amount, "decision": decision}


class AnalyzeTest(unittest.TestCase):
    def check(self, requests, leader, price):
        return analyze(requests, [{"auction": "a", "leader": leader, "price": price}])

    def test_poprawna_historia(self):
        stats = self.check([request(0, 1, "Ala", 1000), request(2, 3, "Jan", 1100),
                            request(2, 3, "Ola", 1100, "odrzucona")], "Jan", 1100)
        self.assertEqual((stats["podwojne"], stats["cofniecia"], stats["zly_wynik"]),
                         (0, 0, "0/1"))

    def test_dwoch_zwyciezcow(self):
        stats = self.check([request(0, 1, "Ala", 1000), request(0, 2, "Jan", 1000)],
                           "Jan", 1000)
        self.assertEqual((stats["podwojne"], stats["zly_wynik"]), (1, "1/1"))

    def test_cena_nadpisana_w_dol(self):
        stats = self.check([request(0, 1, "Ala", 1300), request(2, 3, "Jan", 1100)],
                           "Jan", 1100)
        self.assertEqual((stats["cofniecia"], stats["zly_wynik"]), (1, "1/1"))


class ClockTest(unittest.TestCase):
    def test_jeden_zly_zegar_i_jeden_martwy_wezel(self):
        """Każdy "węzeł" to przesunięcie jego zegara, None to węzeł, który nie działa."""
        def execute(query, host, timeout):
            if host is None:
                raise OperationTimedOut()
            row = SimpleNamespace(t=uuid_from_time(time.time() + host))
            return SimpleNamespace(one=lambda: row)

        store = CassandraStore.__new__(CassandraStore)
        store._session = SimpleNamespace(execute=execute)
        store._cluster = SimpleNamespace(
            metadata=SimpleNamespace(all_hosts=lambda: [0, -3600, None, 0]))
        store._clock_offset = store._measure_clock()
        self.assertAlmostEqual(store.now(), time.time(), delta=0.05)


class BiddingTest(unittest.TestCase):
    def test_zasady_w_obu_wersjach(self):
        for bid in (naive_bid, checked_bid):
            store = MemoryStore(0)
            auction = store.create_auction("Mustang", 1000, 100, 0.3)
            self.assertEqual(bid(store, auction, "Ala", 0), (ACCEPTED, 1000))
            self.assertEqual(bid(store, auction, "Ala", 0)[0], LEADING)
            time.sleep(0.2)
            self.assertEqual(bid(store, auction, "Jan", 1), (ACCEPTED, 1200))
            time.sleep(0.2)  # razem 0.4 s, ale oferta Jana zresetowała czas
            self.assertEqual(bid(store, auction, "Ala", 0), (ACCEPTED, 1300))
            time.sleep(0.35)
            self.assertEqual(bid(store, auction, "Jan", 0)[0], ENDED)

    def test_spozniony_insert(self):
        """Po co czekanie: Ala ma wcześniejszy timeuuid, ale jej INSERT się spóźnia."""
        class SlowStore(MemoryStore):
            def insert_bid(self, auction, amount, bid_id, user):
                if user == "Ala":
                    time.sleep(0.1)
                super().insert_bid(auction, amount, bid_id, user)

        for delay, winners in ((0, {"Ala", "Jan"}), (0.2, {"Ala"})):
            store = SlowStore(0)
            auction = store.create_auction("Mustang", 1000, 100, 5)
            accepted = set()

            def bid(user):
                if checked_bid(store, auction, user, 0, delay)[0] == ACCEPTED:
                    accepted.add(user)

            ala = threading.Thread(target=bid, args=("Ala",))
            ala.start()
            time.sleep(0.03)
            bid("Jan")
            ala.join()
            self.assertEqual(accepted, winners)

    def test_oferta_zapisana_po_koncu_aukcji(self):
        """Jan zdążył sprawdzić czas, ale zapis dotarł, gdy Ala już wygrała."""
        class SlowStore(MemoryStore):
            def insert_bid(self, auction, amount, bid_id, user):
                if user == "Jan":
                    time.sleep(0.5)
                super().insert_bid(auction, amount, bid_id, user)

        store = SlowStore(0)
        auction = store.create_auction("Mustang", 1000, 100, 0.3)
        checked_bid(store, auction, "Ala", 0, 0.05)
        self.assertEqual(checked_bid(store, auction, "Jan", 0, 0.05)[0], WITHDRAWN)
        top = store.read_top_bid(auction)
        self.assertEqual(top.leader, "Ala")
        self.assertTrue(is_over(auction, top, store.now(), 0.05))

    def test_wynik_ostateczny_dopiero_po_delay(self):
        store = MemoryStore(0)
        auction = store.create_auction("Mustang", 1000, 100, 1)
        end = auction.created_at + auction.timeout
        self.assertTrue(is_over(auction, None, end + 0.03))
        self.assertFalse(is_over(auction, None, end + 0.03, 0.05))
        self.assertTrue(is_over(auction, None, end + 0.07, 0.05))

    def test_timeout_zapisu(self):
        """Zapis dotarł, ale klient dostał błąd: raz, a potem za każdym razem."""
        class BrokenStore(MemoryStore):
            def __init__(self, failures, delete_works=True):
                super().__init__(0)
                self.failures, self.delete_works = failures, delete_works

            def insert_bid(self, *args):
                super().insert_bid(*args)
                if self.failures:
                    self.failures -= 1
                    raise WriteTimeout("test", write_type=0)

            def delete_bid(self, *args):
                if not self.delete_works:
                    raise WriteTimeout("test", write_type=0)
                super().delete_bid(*args)

        for store, expected, left in ((BrokenStore(1), ACCEPTED, 1),
                                      (BrokenStore(99), WITHDRAWN, 0),
                                      (BrokenStore(99, delete_works=False), UNCERTAIN, 1)):
            auction = store.create_auction("Mustang", 1000, 100, 5)
            self.assertEqual(checked_bid(store, auction, "Jan", 0, 0.5), (expected, 1000))
            self.assertEqual(len(store.bids[auction.id]), left)

    def test_stress_na_atrapie(self):
        with tempfile.TemporaryDirectory() as logs:
            args = parse_args(["--requests", "50", "--timeout", "1", "--delay", "30",
                               "--logs", logs])
            stats = {}
            for mode in MODES:
                run_mode(MemoryStore(), mode, args)
                stats[mode] = analyze(read_csv(Path(logs) / f"{mode}.csv"),
                                      read_csv(Path(logs) / f"{mode}_wyniki.csv"))
            print()
            summarize(logs)
        naive, check, wait = (stats[mode] for mode in MODES)
        self.assertGreater(naive["podwojne"], 0)
        self.assertLess(check["anomalie_proc"], naive["anomalie_proc"])
        self.assertEqual((wait["anomalie_proc"], wait["zly_wynik"]), (0, "0/5"))
        self.assertEqual(check["cofniecia"] + wait["cofniecia"], 0)


if __name__ == "__main__":
    unittest.main()
