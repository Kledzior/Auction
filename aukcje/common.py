"""To, co wspólne dla konsoli i GUI: losowanie aukcji, oferty i opis stanu."""

import os
import random
import uuid
from concurrent.futures import ThreadPoolExecutor

from bidding import (ACCEPTED, DB_ERRORS, ENDED, LEADING, REJECTED, TOO_LOW, UNCERTAIN,
                     WITHDRAWN, checked_bid, is_over, minimum)
from store import Auction, CassandraStore

# Wszyscy licytujący w tej samej aukcji muszą mieć ten sam DELAY, bo to umowa między
# klientami (patrz bidding.py). Człowiekowi 200 ms nie przeszkadza, a daje zapas na lagi.
DELAY = 0.2
MAX_PRICE = 2_000_000_000  # int w CQL ma 32 bity

ROUND = 30     # co tyle sekund pojawia się nowa aukcja
TIMEOUT = 60   # aukcja kończy się tyle sekund po ostatniej ofercie
CLOSED = 5     # tyle zakończonych aukcji pokazujemy
NAMESPACE = uuid.UUID("5b0f3a52-7c1e-4d0b-9a64-2f8e6c1d7a90")  # stały, z niego powstają id aukcji
CARS = [  # nazwa, cena startowa, krok
    ("Ford Mustang 1967", 1000, 100),
    ("Chevrolet Camaro 1969", 1200, 100),
    ("Dodge Charger 1970", 1500, 100),
    ("Pontiac GTO 1965", 900, 50),
    ("Plymouth Barracuda 1971", 1800, 200),
    ("Chevrolet Corvette 1963", 2500, 250),
    ("Shelby Cobra 1965", 5000, 500),
    ("Jaguar E-Type 1961", 3000, 250),
    ("Porsche 911 1973", 2800, 200),
    ("BMW 2002 1972", 800, 50),
    ("Mercedes 300 SL 1955", 9000, 500),
    ("Volkswagen Garbus 1968", 400, 50),
    ("Fiat 126p 1976", 200, 20),
    ("FSO Polonez 1980", 300, 20),
    ("Syrena 105 1974", 250, 20),
]

MESSAGES = {
    ACCEPTED: "Prowadzisz z ofertą {amount}.",
    REJECTED: "Ktoś był szybszy albo dał więcej niż {amount}.",
    LEADING: "Już prowadzisz, nie musisz przebijać.",
    ENDED: "Ta aukcja już się skończyła.",
    TOO_LOW: "{amount} to za mało. Cena mogła właśnie wzrosnąć.",
    WITHDRAWN: "Baza odpowiedziała za późno, więc oferta {amount} została wycofana. "
               "Spróbuj ponownie.",
    UNCERTAIN: "Baza nie odpowiada. Nie wiadomo, czy oferta {amount} została zapisana.",
}

_pool = ThreadPoolExecutor(10)


def add_connection_args(parser):
    parser.add_argument("--hosts", default=os.environ.get("CASSANDRA_HOSTS", "127.0.0.1"))
    parser.add_argument("--rf", type=int, default=3, help="replication factor")


def connect(args):
    return CassandraStore(args.hosts.split(","), args.rf)


def _text(value, label, longest):
    value = str(value or "").strip()
    if not 1 <= len(value) <= longest:
        raise ValueError(f"{label}: wpisz od 1 do {longest} znaków")
    return value


def _number(value, label, lowest, highest):
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label}: wpisz liczbę całkowitą") from None
    if not lowest <= value <= highest:
        raise ValueError(f"{label}: wpisz liczbę od {lowest} do {highest}")
    return value


def draw_auction(store):
    """Zapisuje aukcję bieżącej rundy, jeśli ten proces jeszcze tego nie zrobił.

    Wszystko zależy tylko od numeru rundy, więc każda kopia programu zapisze identyczny
    wiersz pod tym samym kluczem. Dlatego nie ma duplikatów i kopie nie muszą się umawiać.
    """
    number = int(store.now() // ROUND)
    if store.last_round == number:
        return
    name, start_price, step = random.Random(number).choice(CARS)
    store.publish_auction(Auction(uuid.uuid5(NAMESPACE, str(number)), name, start_price, step,
                                  TIMEOUT, number * ROUND))
    store.last_round = number  # dopiero teraz: po błędzie bazy spróbujemy ponownie


def find_auction(store, auction_id):
    try:
        auction = store.get_auction(uuid.UUID(str(auction_id)))
    except ValueError:
        auction = None
    if auction is None:
        raise ValueError("Nie ma takiej aukcji")
    return auction


def place_bid(store, auction, user, amount):
    """Zwraca (decyzja, komunikat dla człowieka)."""
    user = _text(user, "Nick", 30)
    amount = _number(amount, "Kwota", 1, MAX_PRICE)
    decision, _ = checked_bid(store, auction, user, 0, DELAY, amount)
    return decision, MESSAGES[decision].format(amount=amount)


def describe(store, auction):
    """Stan aukcji: trwa, rozstrzyganie (mogą dotrzeć ostatnie oferty) albo koniec."""
    state = store.read_top_bid(auction)
    now = store.now()
    if not is_over(auction, state, now):
        status = "trwa"
    elif not is_over(auction, state, now, DELAY):
        status = "rozstrzyganie"
    else:
        status = "koniec"
    last = state.bid_at if state else auction.created_at
    return {
        "id": str(auction.id), "name": auction.name, "status": status,
        "price": state.price if state else None, "leader": state.leader if state else None,
        "minimum": minimum(auction, state), "step": auction.step, "timeout": auction.timeout,
        "left": round(max(0, last + auction.timeout - now), 1), "end": last + auction.timeout,
    }


def describe_all(store):
    """Wszystkie trwające aukcje i kilka ostatnio zakończonych."""
    draw_auction(store)
    # Równolegle, żeby jeden wolny odczyt nie opóźniał pozostałych.
    auctions = list(_pool.map(lambda auction: describe(store, auction), store.list_auctions()))
    running = [auction for auction in auctions if auction["status"] != "koniec"]
    closed = [auction for auction in auctions if auction["status"] == "koniec"]
    return running + sorted(closed, key=lambda auction: -auction["end"])[:CLOSED]
