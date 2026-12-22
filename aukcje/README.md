# Aukcje w Cassandrze

Trzy sposoby użycia, wszystkie na tej samej logice:

| Program | Do czego |
| --- | --- |
| `konsola.py` | licytowanie w konsoli |
| `gui.py` | licytowanie w przeglądarce |
| `stress.py` | automatyczne obciążenie i liczenie anomalii |

Stress test porównuje trzy sposoby składania ofert i liczy anomalie.
Nie używamy lightweight transactions.

| Tryb | Co robi |
| --- | --- |
| naiwny | SELECT, sprawdzenie, UPDATE jednego wiersza |
| sprawdzenie | SELECT, INSERT nowej oferty, ponowny SELECT |
| sprawdzenie+czekanie | to samo, ale przed ponownym SELECT czeka `--delay` ms, a spóźnione oferty się wycofują |

## Jak działa wersja z czekaniem

`delay` to umowa między klientami: zapis dociera najpóźniej `delay` po czasie z `bid_id`.
Kto się spóźni, usuwa swoją ofertę (`wycofana`). Dlatego:

- po odczekaniu `delay` widać już wszystkie oferty z wcześniejszym `bid_id`,
  więc dwie osoby nie usłyszą "prowadzisz" przy tej samej kwocie,
- wynik jest ostateczny po `timeout + delay` od ostatniej oferty, a oferta
  zapisana później nie zmienia zwycięzcy.

Pozostałe zabezpieczenia:

- **Timeout zapisu**: ponawiamy INSERT z tym samym `bid_id`, więc nie powstanie druga
  oferta. Gdy to nie pomaga, wycofujemy ją. DELETE ma późniejszy znacznik czasu, więc
  wygra też z zapisem, który wciąż jest w drodze (last write wins).
- **Zawieszony węzeł**: po 200 ms sterownik pyta równolegle następny węzeł.
- **Zegary**: klient liczy czas według mediany zegarów węzłów, zmierzonej przy starcie.
  Zły zegar klienta albo jednego z trzech węzłów nie przeszkadza.

Znane ograniczenia (pełne rozwiązanie wymagałoby LWT):

- Spóźniona oferta jest przez chwilę widoczna, zanim się wycofa. Ktoś może w tym czasie
  usłyszeć "odrzucona", a potem jednak wygrać. `zly_wynik` liczy taki przypadek.
- Gdy nie działa większość węzłów dłużej niż `timeout`, aukcja kończy się z ostatnią
  ofertą, która zdążyła dotrzeć do bazy. Nie przedłużamy jej.
- Zegary mierzymy raz, więc zmiana czasu na większości węzłów w trakcie testu zaszkodzi.

## Uruchomienie (Docker, 3 węzły, ok. 4 GB RAM)

    docker compose run --rm app python stress.py

Za pierwszym razem pobiera obrazy i czeka, aż węzły wstaną po kolei (kilka minut).
Kolejne uruchomienia są szybkie. Sprzątanie po wszystkim: `docker compose down -v`.

Za słaby komputer? Jeden węzeł:

    docker compose down -v
    docker compose up -d --wait cassandra1
    docker compose run --rm --no-deps app python stress.py --rf 1

## Licytowanie

Konsola (każda osoba w swoim oknie):

    docker compose run --rm app python konsola.py --user Ala

Przeglądarka, http://localhost:8000:

    docker compose up gui

Druga, niezależna kopia GUI na porcie 8001:

    docker compose run --rm -p 8001:8000 app python gui.py --listen 0.0.0.0

Dwie osoby na jednym komputerze: dwie karty, `/?nick=Ala` i `/?nick=Jan`. Nie ma haseł,
nick to tylko podpis. Awarię węzła na żywo pokazuje `docker compose pause cassandra3`
i potem `docker compose unpause cassandra3`.

Konsola i GUI używają wersji z czekaniem (200 ms). Aukcje stress testu nie trafiają na ich listę.

## Test z awarią węzłów

    python awaria.py pause cassandra3 --seconds 4
    python awaria.py pause cassandra2 cassandra3 --seconds 8
    python awaria.py kill cassandra3

Uruchamiać na komputerze z Dockerem (nie w kontenerze). Wyniki trafiają do `logs/awaria`.

## Parametry

    python stress.py --threads 20 --requests 100 --auctions 5 --delay 50 --timeout 5

Mniej aukcji albo więcej wątków = więcej konfliktów. Jeden tryb: `--modes naiwny`.
Dużo wycofanych ofert oznacza, że `--delay` jest za krótki dla tej sieci.

## Logi

W `logs/` jest każde żądanie (`<tryb>.csv`), zwycięzcy z bazy (`<tryb>_wyniki.csv`)
i `podsumowanie.csv`. Ponowna analiza bez bazy: `python analyze.py logs`.

- **podwojne**: dwie osoby usłyszały "prowadzisz" przy tej samej kwocie
- **cofniecia**: przyjęto ofertę niższą od wcześniej potwierdzonej
- **anomalie_proc**: jaki % przyjętych ofert to anomalie
- **zly_wynik**: aukcje, w których zwycięzca w bazie to nie jedyna osoba
  z potwierdzoną najwyższą ofertą
- **wycofane**: zapis nie dotarł na czas i klient usunął swoją ofertę
- **niepewne**: baza nie odpowiadała tak długo, że nie wiadomo, czy oferta w niej została
- **bledy**: żądania zakończone wyjątkiem (np. timeout)

## Pliki

`store.py` tabele i zapytania, `bidding.py` oba algorytmy, `common.py` wspólna część
konsoli i GUI, `konsola.py`, `gui.py` (serwer) i `index.html` (strona), `stress.py` wątki i logi,
`analyze.py` liczenie anomalii, `awaria.py` test z awarią węzłów, `test_aukcje.py` testy na atrapie bazy.
