"""Licytowanie w konsoli: python konsola.py --user Ala"""

import argparse
import time

from common import (DB_ERRORS, add_connection_args, connect, describe, describe_all,
                    find_auction, new_auction, place_bid)

HELP = """\
  lista                     aukcje z dziś i wczoraj
  nowa NAZWA                nowa aukcja (cena 1000, krok 100, 60 s od ostatniej oferty)
  nowa NAZWA; CENA; KROK; CZAS
  licytuj NR [KWOTA]        bez kwoty: najniższa możliwa
  historia NR               najwyższe oferty
  obserwuj NR               zmiany na żywo, Ctrl+C przerywa
  pomoc, koniec"""


class Console:
    def __init__(self, store, user):
        self.store, self.user = store, user
        self.ids = []  # numery z ostatnio wyświetlonej listy

    def run(self, line):
        """Wykonuje jedno polecenie. Zwraca False, gdy użytkownik kończy."""
        command, _, rest = line.strip().partition(" ")
        actions = {"lista": self.show_list, "nowa": self.create, "licytuj": self.bid,
                   "historia": self.history, "obserwuj": self.watch,
                   "pomoc": lambda _: print(HELP)}
        if command == "koniec":
            return False
        if not command:
            return True
        try:
            if command not in actions:
                raise ValueError("Nie znam tego polecenia. Wpisz: pomoc")
            actions[command](rest.strip())
        except ValueError as error:
            print(error)
        except DB_ERRORS as error:
            print(f"Baza nie odpowiada ({type(error).__name__}). Spróbuj ponownie.")
        return True

    def show_list(self, _=""):
        auctions = describe_all(self.store)
        self.ids = [auction["id"] for auction in auctions]
        if not auctions:
            print("Nie ma aukcji. Załóż pierwszą: nowa Ford Mustang 1967")
        for number, auction in enumerate(auctions, 1):
            print(f"{number:>3}. {auction['name']:<28} {self.status(auction)}")

    @staticmethod
    def status(auction):
        leader = f"{auction['price']} ({auction['leader']})" if auction["leader"] else "brak ofert"
        if auction["status"] == "koniec":
            return f"koniec, wygrywa {leader}" if auction["leader"] else "koniec, brak ofert"
        if auction["status"] == "rozstrzyganie":
            return f"{leader}, rozstrzyganie"
        return f"{leader}, zostało {auction['left']:.0f} s, minimum {auction['minimum']}"

    def pick(self, number):
        if not number.isdigit() or not 1 <= int(number) <= len(self.ids):
            raise ValueError("Podaj numer aukcji z polecenia: lista")
        return find_auction(self.store, self.ids[int(number) - 1])

    def create(self, rest):
        auction = new_auction(self.store, *[part.strip() for part in rest.split(";")][:4])
        print(f"Założono: {auction.name}")
        self.show_list()

    def bid(self, rest):
        number, _, amount = rest.partition(" ")
        auction = self.pick(number)
        amount = amount.strip() or describe(self.store, auction)["minimum"]
        print(place_bid(self.store, auction, self.user, amount)[1])

    def history(self, rest):
        bids = self.store.read_bids(self.pick(rest))
        for bid in bids:
            when = time.strftime("%H:%M:%S", time.localtime(bid.bid_at))
            print(f"  {when}  {bid.price:>8}  {bid.leader}")
        if not bids:
            print("Brak ofert")

    def watch(self, rest):
        auction, previous = self.pick(rest), None
        try:
            while True:
                now = describe(self.store, auction)
                if (now["price"], now["leader"], now["status"]) != previous:
                    print(f"  {time.strftime('%H:%M:%S')}  {self.status(now)}", flush=True)
                    previous = now["price"], now["leader"], now["status"]
                if now["status"] == "koniec":
                    return
                time.sleep(0.5)
        except KeyboardInterrupt:
            print()


def main():
    parser = argparse.ArgumentParser(description="Licytowanie w konsoli")
    parser.add_argument("--user", help="Twój nick")
    add_connection_args(parser)
    args = parser.parse_args()
    user = args.user
    while not user or len(user) > 30:
        user = input("Twój nick (do 30 znaków): ").strip()

    store = connect(args)
    console = Console(store, user)
    print(f"Licytujesz jako {user}. Polecenia:\n{HELP}\n")
    console.run("lista")
    try:
        while console.run(input(f"\n{user}> ")):
            pass
    except (EOFError, KeyboardInterrupt):
        print()
    finally:
        store.close()


if __name__ == "__main__":
    main()
