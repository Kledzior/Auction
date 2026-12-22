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
from common import describe, new_auction, place_bid
from gui import make_server
from konsola import Console
from store import Auction, CassandraStore, State, unix_time_from_uuid1
from stress import parse_args, run_mode


class MemoryStore:
    def __init__(self, latency=0.004):
        self.latency = latency
        self.state, self.bids, self.auctions = {}, {}, {}
        self.lock = threading.Lock()

    def now(self):
        return time.time()

    def _network(self):
        delay = random.uniform(0, self.latency)
        if random.random() < 0.05:  # co jakiś czas sieć się zacina
            delay *= 5
        time.sleep(delay)

    def create_auction(self, name, start_price, step, timeout, listed=False):
        auction = Auction(uuid.uuid4(), name, start_price, step, timeout, time.time())
        self.bids[auction.id] = []
        self.auctions[auction.id] = auction
        return auction

    def get_auction(self, auction_id):
        return self.auctions.get(auction_id)

    def list_auctions(self):
        return list(self.auctions.values())[::-1]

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
        auction = new_auction(self.store, "Mustang", "1000", "100", "60")
        self.assertEqual(place_bid(self.store, auction, "Ala", "1000")[0], ACCEPTED)
        self.assertEqual(place_bid(self.store, auction, "Jan", 1099)[0], TOO_LOW)
        self.assertEqual(place_bid(self.store, auction, "Jan", 1100)[0], ACCEPTED)
        self.assertEqual(self.store.read_top_bid(auction).price, 1100)
        for user, amount in (("", 1200), ("Ala", "duzo"), ("Ala", -5), ("Ala", 3_000_000_000)):
            with self.assertRaises(ValueError):
                place_bid(self.store, auction, user, amount)

    def test_stan_aukcji(self):
        auction = new_auction(self.store, "Mustang", timeout=5)
        self.assertEqual(describe(self.store, auction)["status"], "trwa")
        for seconds, status in ((5.1, "rozstrzyganie"), (5.3, "koniec")):
            old = auction._replace(created_at=auction.created_at - seconds)
            self.assertEqual(describe(self.store, old)["status"], status)

    def test_konsola(self):
        ala, jan = Console(self.store, "Ala"), Console(self.store, "Jan")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            ala.run("nowa Ford Mustang; 500; 50; 60")
            jan.run("lista")
            for console, line in ((ala, "licytuj 1"), (jan, "licytuj 1 700"), (ala, "licytuj 1 600"),
                                  (ala, "historia 1"), (ala, "licytuj 9"), (ala, "bzdura")):
                self.assertTrue(console.run(line))
            self.assertFalse(ala.run("koniec"))
        for text in ("Prowadzisz z ofertą 500", "Prowadzisz z ofertą 700", "600 to za mało",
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
        form = {"name": "Mustang", "start": "1000", "step": "100", "timeout": "60"}
        auction = json.loads(call("/api/auctions", form)[1])["id"]
        bid = {"auction": auction, "user": "Ala", "amount": 1200}
        self.assertEqual(json.loads(call("/api/bid", bid)[1])["decision"], ACCEPTED)
        state = json.loads(call("/api/state")[1])["auctions"][0]
        self.assertEqual((state["price"], state["leader"], state["minimum"]), (1200, "Ala", 1300))
        self.assertEqual(json.loads(call(f"/api/bids/{auction}")[1])[0]["user"], "Ala")
        self.assertEqual(call("/api/auctions", {**form, "timeout": "1"})[0], 400)
        self.assertEqual(call("/api/bids/zle-id")[0], 400)
        self.assertEqual(call("/api/bid", bid, "text/plain")[0], 415)
        self.assertEqual(call("/nie-ma")[0], 404)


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
