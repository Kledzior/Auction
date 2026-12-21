# Aukcje w Cassandrze

Stress test porównuje trzy sposoby składania ofert i liczy anomalie.
Nie używamy lightweight transactions.

| Tryb | Co robi |
| --- | --- |
| naiwny | SELECT, sprawdzenie, UPDATE jednego wiersza |
| sprawdzenie | SELECT, INSERT nowej oferty, ponowny SELECT |
| sprawdzenie+czekanie | to samo, ale przed ponownym SELECT czeka `--delay` ms |

## Uruchomienie (Docker, 3 węzły, ok. 4 GB RAM)

    docker compose run --rm app python stress.py

Za pierwszym razem pobiera obrazy i czeka, aż węzły wstaną po kolei (kilka minut).
Kolejne uruchomienia są szybkie. Sprzątanie po wszystkim: `docker compose down -v`.

Za słaby komputer? Jeden węzeł:

    docker compose down -v
    docker compose up -d --wait cassandra1
    docker compose run --rm --no-deps app python stress.py --rf 1

## Parametry

    python stress.py --threads 20 --requests 100 --auctions 5 --delay 50 --timeout 5

Mniej aukcji albo więcej wątków = więcej konfliktów.

## Logi

W `logs/` jest każde żądanie (`<tryb>.csv`), zwycięzcy z bazy (`<tryb>_wyniki.csv`)
i `podsumowanie.csv`. Ponowna analiza bez bazy: `python analyze.py logs`.

- **podwojne**: dwie osoby usłyszały "prowadzisz" przy tej samej kwocie
- **cofniecia**: przyjęto ofertę niższą od wcześniej potwierdzonej
- **anomalie_proc**: jaki % przyjętych ofert to anomalie
- **zly_wynik**: aukcje, w których zwycięzca w bazie to nie jedyna osoba
  z potwierdzoną najwyższą ofertą
- **bledy**: żądania zakończone wyjątkiem (np. timeout); gdy nie jest to 0,
  powtórz test, bo nie wiadomo, czy taki zapis dotarł do bazy

## Pliki

`store.py` tabele i zapytania, `bidding.py` oba algorytmy, `stress.py` wątki i logi,
`analyze.py` liczenie anomalii, `test_aukcje.py` testy na atrapie bazy.
