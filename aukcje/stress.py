"""Stress test: wiele wątków naraz licytuje te same aukcje.

python stress.py --threads 20 --requests 100 --auctions 5
"""

import argparse
import csv
import os
import random
import sys
import threading
import time
from pathlib import Path

from analyze import MODES, summarize
from bidding import checked_bid, is_over, naive_bid

CARS = ["Ford Mustang 1967", "Chevrolet Camaro 1969", "Dodge Charger 1970",
        "Pontiac GTO 1965", "Plymouth Barracuda 1971"]


def run_mode(store, mode, args):
    """Jeden przebieg testu. Zapisuje każde żądanie i wyniki aukcji do CSV."""
    naive = mode == "naiwny"
    delay = args.delay / 1000 if mode == "sprawdzenie+czekanie" else 0
    auctions = [store.create_auction(CARS[i % len(CARS)], 1000, 100, args.timeout)
                for i in range(args.auctions)]
    barrier = threading.Barrier(args.threads)  # wszyscy ruszają naraz
    logs = [[] for _ in range(args.threads)]   # każdy wątek ma swoją listę

    def bidder(number):
        user = f"user{number}"
        barrier.wait()
        for _ in range(args.requests):
            auction, jump = random.choice(auctions), random.randint(0, 2)
            start, amount = time.time(), None
            try:
                if naive:
                    decision, amount = naive_bid(store, auction, user, jump)
                else:
                    decision, amount = checked_bid(store, auction, user, jump, delay)
            except Exception as error:  # np. timeout; test ma lecieć dalej
                decision = "blad"
                print(f"{user}: {error}", file=sys.stderr)
            logs[number].append((start, time.time(), auction.id, user, amount, decision))

    threads = [threading.Thread(target=bidder, args=(n,)) for n in range(args.threads)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # Nikt już nie licytuje, więc czekamy, aż aukcje same się zakończą.
    time.sleep(args.timeout + 0.1)
    results = []
    for auction in auctions:
        state = store.read_state(auction) if naive else store.read_top_bid(auction)
        if not is_over(auction, state):
            print(f"Uwaga: aukcja {auction.name} jeszcze trwa", file=sys.stderr)
        results.append((auction.id, auction.name, state.price if state else "",
                        state.leader if state else ""))

    Path(args.logs).mkdir(exist_ok=True)
    save(args.logs, mode, ["start", "end", "auction", "user", "amount", "decision"],
         sorted((row for log in logs for row in log), key=lambda row: row[0]))
    save(args.logs, f"{mode}_wyniki", ["auction", "name", "price", "leader"], results)


def save(directory, name, header, rows):
    with open(Path(directory) / f"{name}.csv", "w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(header)
        writer.writerows(rows)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Stress test aukcji w Cassandrze")
    parser.add_argument("--threads", type=int, default=20, help="liczba wątków")
    parser.add_argument("--requests", type=int, default=100, help="żądań na wątek")
    parser.add_argument("--auctions", type=int, default=5, help="aukcji naraz")
    parser.add_argument("--delay", type=float, default=50,
                        help="czekanie przed ponownym SELECT, w ms")
    parser.add_argument("--timeout", type=float, default=5,
                        help="aukcja kończy się tyle sekund po ostatniej ofercie")
    parser.add_argument("--rf", type=int, default=3, help="replication factor")
    parser.add_argument("--hosts", default=os.environ.get("CASSANDRA_HOSTS", "127.0.0.1"))
    parser.add_argument("--logs", default="logs", help="katalog na logi")
    return parser.parse_args(argv)


def main():
    from store import CassandraStore

    args = parse_args()
    store = CassandraStore(args.hosts.split(","), args.rf)
    try:
        for mode in MODES:
            print(f"Test: {mode} ({args.threads} wątków x {args.requests} żądań)", flush=True)
            run_mode(store, mode, args)
    finally:
        store.close()
    print()
    summarize(args.logs)


if __name__ == "__main__":
    main()
