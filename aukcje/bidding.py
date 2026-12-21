"""Dwa sposoby składania oferty: naiwny i poprawiony."""

import time

from cassandra.util import uuid_from_time

ACCEPTED = "przyjeta"      # użytkownik dostał odpowiedź "prowadzisz"
REJECTED = "odrzucona"     # ktoś był szybszy
LEADING = "juz_prowadzi"   # nie przebijamy samych siebie
ENDED = "koniec"           # minął czas od ostatniej oferty


def is_over(auction, state):
    """Każda oferta resetuje czas, więc liczymy go od ostatniej oferty."""
    last = state.bid_at if state else auction.created_at
    return time.time() > last + auction.timeout


def _prepare(auction, state, user, jump):
    """Zwraca (powód_odmowy, kwota). jump = o ile kroków ponad minimum."""
    if is_over(auction, state):
        return ENDED, None
    if state is None:
        return None, auction.start_price + jump * auction.step
    if state.leader == user:
        return LEADING, None
    return None, state.price + (1 + jump) * auction.step


def naive_bid(store, auction, user, jump):
    """SELECT, sprawdzenie, UPDATE.

    Między SELECT a UPDATE ktoś inny może zrobić to samo. Oba zapisy się udadzą,
    późniejszy nadpisze wcześniejszy, a obie osoby usłyszą, że prowadzą.
    """
    refusal, amount = _prepare(auction, store.read_state(auction), user, jump)
    if refusal:
        return refusal, amount
    store.overwrite_state(auction, amount, user)
    return ACCEPTED, amount


def checked_bid(store, auction, user, jump, delay=0):
    """SELECT, INSERT, (czekanie), ponowny SELECT.

    Oferta liczy się dopiero wtedy, gdy po zapisie nadal jest na szczycie.
    delay daje czas, żeby dotarły oferty z wcześniejszym timeuuid, które
    są jeszcze w drodze do bazy.
    """
    refusal, amount = _prepare(auction, store.read_top_bid(auction), user, jump)
    if refusal:
        return refusal, amount
    bid_id = uuid_from_time(time.time())
    store.insert_bid(auction, amount, bid_id, user)
    if delay:
        time.sleep(delay)
    top = store.read_top_bid(auction)
    return (ACCEPTED if top.bid_id == bid_id else REJECTED), amount
