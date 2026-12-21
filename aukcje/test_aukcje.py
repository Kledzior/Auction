"""Testy logiki bez Cassandry: python -m unittest -v

MemoryStore to atrapa bazy z losowym opóźnieniem i zacięciami. Służy tylko do testów,
wyniki do opisu projektu trzeba zmierzyć na prawdziwej Cassandrze.
"""

import random
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path

from analyze import MODES, analyze, read_csv, summarize
from bidding import ACCEPTED, ENDED, LEADING, checked_bid, naive_bid
from store import Auction, State, unix_time_from_uuid1
from stress import parse_args, run_mode


class MemoryStore:
    def __init__(self, latency=0.004):
        self.latency = latency
        self.state, self.bids = {}, {}
        self.lock = threading.Lock()

    def _network(self):
        delay = random.uniform(0, self.latency)
        if random.random() < 0.05:  # co jakiś czas sieć się zacina
            delay *= 5
        time.sleep(delay)

    def create_auction(self, name, start_price, step, timeout):
        auction = Auction(uuid.uuid4(), name, start_price, step, timeout, time.time())
        self.bids[auction.id] = []
        return auction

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
            self.bids[auction.id].append((amount, bid_id, user))
        self._network()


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
        self.assertLess(wait["anomalie_proc"], naive["anomalie_proc"] / 10)
        self.assertEqual(check["cofniecia"] + wait["cofniecia"], 0)


if __name__ == "__main__":
    unittest.main()
