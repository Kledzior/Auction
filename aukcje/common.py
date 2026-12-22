"""To, co wspólne dla konsoli i GUI: zakładanie aukcji, oferty i opis stanu."""

import os
import uuid
from concurrent.futures import ThreadPoolExecutor

from bidding import (ACCEPTED, DB_ERRORS, ENDED, LEADING, REJECTED, TOO_LOW, UNCERTAIN,
                     WITHDRAWN, checked_bid, is_over, minimum)

# Wszyscy licytujący w tej samej aukcji muszą mieć ten sam DELAY, bo to umowa między
# klientami (patrz bidding.py). Człowiekowi 200 ms nie przeszkadza, a daje zapas na lagi.
DELAY = 0.2
MAX_PRICE = 2_000_000_000  # int w CQL ma 32 bity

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
    from store import CassandraStore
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


def new_auction(store, name, start_price=1000, step=100, timeout=60):
    return store.create_auction(
        _text(name, "Nazwa", 60), _number(start_price, "Cena startowa", 1, MAX_PRICE),
        _number(step, "Krok", 1, 1_000_000), _number(timeout, "Czas", 5, 3600), listed=True)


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
        "left": round(max(0, last + auction.timeout - now), 1),
    }


def describe_all(store):
    """Równolegle, żeby jeden wolny odczyt nie opóźniał pozostałych."""
    return list(_pool.map(lambda auction: describe(store, auction), store.list_auctions()))
