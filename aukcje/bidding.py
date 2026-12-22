"""Dwa sposoby składania oferty: naiwny i poprawiony."""

import time

from cassandra import DriverException
from cassandra.cluster import NoHostAvailable
from cassandra.util import uuid_from_time

ACCEPTED = "przyjeta"      # użytkownik dostał odpowiedź "prowadzisz"
REJECTED = "odrzucona"     # po zapisie na szczycie była już inna oferta
LEADING = "juz_prowadzi"   # nie przebijamy samych siebie
ENDED = "koniec"           # minął czas od ostatniej oferty
WITHDRAWN = "wycofana"     # zapis się nie udał albo dotarł za późno, usunęliśmy go
TOO_LOW = "za_malo"        # podana kwota jest niższa niż minimum
UNCERTAIN = "niepewna"     # baza nie odpowiada, nie wiemy, czy oferta w niej została

DB_ERRORS = (DriverException, NoHostAvailable)
CLOCK_ERROR = 0.01  # zapas na niedokładność synchronizacji zegarów, w sekundach


def is_over(auction, state, now, delay=0):
    """Każda oferta resetuje czas, więc liczymy go od ostatniej oferty.

    Bez delay: czy można jeszcze licytować. Z delay: czy wynik jest ostateczny,
    czyli czy dotarły też oferty złożone w ostatniej chwili.
    """
    last = state.bid_at if state else auction.created_at
    return now > last + auction.timeout + (delay + CLOCK_ERROR if delay else 0)


def minimum(auction, state):
    return state.price + auction.step if state else auction.start_price


def _prepare(auction, state, user, jump, now, amount=None):
    """Zwraca (powód_odmowy, kwota).

    Stress test podaje jump, czyli o ile kroków ponad minimum. Człowiek podaje
    konkretną kwotę, żeby nie zapłacić więcej, gdy cena zdążyła wzrosnąć.
    """
    if is_over(auction, state, now):
        return ENDED, None
    if state and state.leader == user:
        return LEADING, None
    lowest = minimum(auction, state)
    if amount is None:
        return None, lowest + jump * auction.step
    return (TOO_LOW if amount < lowest else None), amount


def _retry(action, attempts):
    """Powtarza zapytanie. Wolno, bo wszystkie zapytania tutaj są idempotentne."""
    for attempt in range(attempts):
        try:
            return action()
        except DB_ERRORS:
            if attempt == attempts - 1:
                raise
            time.sleep(0.1 * (attempt + 1))


def naive_bid(store, auction, user, jump):
    """SELECT, sprawdzenie, UPDATE.

    Między SELECT a UPDATE ktoś inny może zrobić to samo. Oba zapisy się udadzą,
    późniejszy nadpisze wcześniejszy, a obie osoby usłyszą, że prowadzą.
    """
    state = store.read_state(auction)
    refusal, amount = _prepare(auction, state, user, jump, store.now())
    if refusal:
        return refusal, amount
    store.overwrite_state(auction, amount, user)
    return ACCEPTED, amount


def checked_bid(store, auction, user, jump, delay=0, amount=None):
    """SELECT, INSERT, (czekanie), ponowny SELECT.

    Oferta liczy się dopiero wtedy, gdy po zapisie nadal jest na szczycie.

    delay to umowa między klientami: zapis dociera najpóźniej delay sekund po
    czasie z bid_id, a kto się spóźni, sam wycofuje swoją ofertę. Dlatego po
    odczekaniu delay widać już wszystkie oferty z wcześniejszym bid_id.
    """
    state = _retry(lambda: store.read_top_bid(auction), 3)
    now = store.now()  # ten sam czas do sprawdzenia końca aukcji i do bid_id
    refusal, amount = _prepare(auction, state, user, jump, now, amount)
    if refusal:
        return refusal, amount
    bid_id = uuid_from_time(now)

    try:
        # Po timeoucie zapis mógł dotrzeć. Ponawiamy z tym samym bid_id, więc
        # powstanie co najwyżej jeden wiersz.
        _retry(lambda: store.insert_bid(auction, amount, bid_id, user), 3)
        if delay:
            if store.now() > now + delay:
                return _withdraw(store, auction, amount, bid_id), amount
            time.sleep(max(0, now + delay + CLOCK_ERROR - store.now()))
        top = _retry(lambda: store.read_top_bid(auction), 3)
    except DB_ERRORS:
        return _withdraw(store, auction, amount, bid_id), amount
    return (ACCEPTED if top and top.bid_id == bid_id else REJECTED), amount


def _withdraw(store, auction, amount, bid_id):
    """Usuwa własną ofertę, której nie możemy potwierdzić.

    DELETE ma późniejszy znacznik czasu niż INSERT (ten sam klient), więc wygra
    też z zapisem, który wciąż jest w drodze (last write wins).
    """
    try:
        _retry(lambda: store.delete_bid(auction, amount, bid_id), 8)
        return WITHDRAWN
    except DB_ERRORS:
        return UNCERTAIN
