# Aukcje w Cassandrze

Projekt zaliczeniowy, Systemy Rozproszone Dużej Skali, Politechnika Poznańska

Autorzy: **[imię, nazwisko, nr indeksu]**, **[imię, nazwisko, nr indeksu]**

## 1. Wprowadzenie

Aplikacja służy do licytowania samochodów. Co 30 s pojawia się nowa aukcja z autem wylosowanym
z listy, z ceną startową i krokiem. Kolejna oferta musi być wyższa od poprzedniej co najmniej o krok. Każda oferta
zeruje zegar, a gdy przez ustalony czas nikt nie przebije, aukcja się kończy i wygrywa
najwyższa oferta.

Trudność polega na tym, że wiele osób licytuje jednocześnie, każda może łączyć się z innym
węzłem, a Cassandra nie ma blokad ani zwykłych transakcji. Chcemy zagwarantować, że:

1. dwie osoby nie usłyszą „prowadzisz" przy tej samej kwocie,
2. przyjęta oferta nie zostanie nadpisana niższą,
3. po zakończeniu aukcji zwycięzcą w bazie jest osoba, której to potwierdzono.

Program jest napisany w Pythonie i działa na trzech węzłach Cassandry 4.1. Składa się z:

- konsoli do licytowania (`konsola.py`) i dodatkowo prostego GUI w przeglądarce (`gui.py`),
- stress testu (`stress.py`), który zapisuje każde żądanie i liczy naruszenia powyższych zasad,
- testu z awarią węzłów lub partycją sieci w trakcie licytacji (`awaria.py`).

Sposób uruchomienia jest w `README.md`.

## 2. Schemat bazy danych

Keyspace `aukcje`: `SimpleStrategy`, `replication_factor` 3.

```sql
-- Opis aukcji, nie zmienia się po utworzeniu
CREATE TABLE auctions (
    auction_id uuid PRIMARY KEY,
    name text, start_price int, step int, timeout double, created_at double);

-- Oferty: każda to nowy wiersz
CREATE TABLE bids (
    auction_id uuid, amount int, bid_id timeuuid, user_name text,
    PRIMARY KEY (auction_id, amount, bid_id))
    WITH CLUSTERING ORDER BY (amount DESC, bid_id ASC);

-- Lista aukcji z danego dnia, od najnowszej
CREATE TABLE auctions_by_day (
    day text, created_at double, auction_id uuid,
    name text, start_price int, step int, timeout double,
    PRIMARY KEY (day, created_at, auction_id))
    WITH CLUSTERING ORDER BY (created_at DESC, auction_id ASC);

-- Tylko dla wersji naiwnej: jeden nadpisywany wiersz na aukcję
CREATE TABLE auction_state (
    auction_id uuid PRIMARY KEY,
    price int, leader text, bid_at double);
```

Tabele powstały pod konkretne zapytania, a każde zapytanie czyta jedną partycję:

| Potrzebna informacja | Zapytanie |
| --- | --- |
| Kto prowadzi? | pierwszy wiersz partycji z `bids` (`LIMIT 1`) |
| Historia ofert | kolejne wiersze tej samej partycji |
| Opis aukcji | `auctions` po `auction_id` |
| Lista aukcji | `auctions_by_day`, osobno dla dziś i wczoraj |

- **Kolejność w `bids` rozstrzyga aukcję.** Najpierw jest najwyższa kwota, a przy równych
  kwotach wcześniejszy `bid_id`. Każdy klient, który widzi te same oferty, wskaże więc tego
  samego zwycięzcę.
- **`auctions_by_day` powtarza dane z `auctions`**, żeby lista nie wymagała przeglądania
  całej tabeli. Partycją jest dzień, więc żadna nie rośnie bez końca.

## 3. Argumentacja przyjętego podejścia

### Dlaczego nie wystarczy SELECT i UPDATE

Wersja naiwna czyta aktualną cenę, sprawdza ją i nadpisuje wiersz. Między odczytem a zapisem
ktoś inny może zrobić to samo. Oba zapisy się udadzą, Cassandra zachowa późniejszy
(last write wins), a obie osoby usłyszą, że prowadzą. Zostawiliśmy tę wersję do porównania.

### Nowy wiersz zamiast nadpisywania i ponowne sprawdzenie

W wersji poprawionej oferta jest nowym wierszem, więc żadna nie ginie. Po zapisie klient
czyta szczyt listy jeszcze raz i dopiero gdy jest tam jego oferta, uznaje ją za przyjętą.

Zapis i odczyt używają poziomu QUORUM. Przy trzech replikach to dwie odpowiedzi, a 2 + 2 > 3,
więc odczyt zawsze trafia na co najmniej jedną replikę z potwierdzonym zapisem. Jednocześnie
system działa dalej po utracie jednego węzła.

### Po co jeszcze czekanie

Samo sprawdzenie ma lukę. Ala i Jan dają tę samą kwotę, Ala ma wcześniejszy `bid_id`, ale jej
zapis się spóźnia:

1. Jan zapisuje ofertę, sprawdza szczyt, widzi siebie i słyszy „prowadzisz".
2. Dociera zapis Ali. Ma wcześniejszy `bid_id`, więc trafia nad ofertę Jana.
3. Ala sprawdza szczyt, widzi siebie i też słyszy „prowadzisz".

Dlatego wszyscy klienci stosują tę samą umowę z parametrem `delay`:

- zapis musi zostać potwierdzony w ciągu `delay` od czasu zapisanego w `bid_id`,
- kto nie zdążył, sam usuwa swoją ofertę i nie słyszy „prowadzisz",
- kto zdążył, czeka do upływu `delay` i dopiero wtedy sprawdza szczyt.

Gdy Jan sprawdza szczyt, każda oferta z wcześniejszym `bid_id` albo jest już widoczna, albo
zostanie wycofana. Z tego samego powodu wynik aukcji jest ostateczny po `timeout + delay`.
Stress test używa 50 ms, a konsola i GUI 200 ms.

### Awarie, opóźnienia i zegary

- **Timeout zapisu.** Nie wiadomo, czy zapis dotarł, więc ponawiamy go z tym samym `bid_id`.
  Powstanie najwyżej jeden wiersz. Gdy to nie pomaga, usuwamy ofertę. DELETE ma późniejszy
  znacznik czasu, więc wygra też z zapisem, który jest jeszcze w drodze.
- **Milczący węzeł.** Po 100 ms bez odpowiedzi sterownik pyta równolegle następny węzeł. Jest
  to bezpieczne, bo wszystkie zapytania są idempotentne. Węzły pytamy po kolei. Domyślna
  polityka sterownika (`TokenAwarePolicy`) w danej aukcji zaczynałaby zawsze od tej samej
  repliki. Test partycji pokazał, że gdy ta replika milczy, w tej aukcji nie da się licytować.
- **Brak większości.** Nie da się wtedy licytować. Wolimy to niż przyjmowanie ofert, których
  nie można sprawdzić.
- **Złe zegary.** Klient nie ufa swojej dacie. Przy starcie pyta węzły o czas i bierze medianę,
  więc jeden źle ustawiony węzeł z trzech nie szkodzi.

### Losowanie aukcji bez koordynatora

Nową aukcję tworzy każda uruchomiona kopia konsoli i GUI, a mimo to powstaje tylko jedna. Auto,
id i czas utworzenia zależą wyłącznie od numeru rundy, czyli czasu bazy podzielonego przez 30 s.
Druga kopia zapisuje więc identyczny wiersz pod tym samym kluczem i nic to nie zmienia. Zamiast
uzgadniać, kto tworzy aukcję, sprawiliśmy, że zapis jest idempotentny.

### Dlaczego nie LWT

Lightweight transactions rozwiązałyby problem wprost, ale każda oferta wymagałaby uzgodnienia
między replikami (Paxos), a przy popularnej aukcji wszyscy rywalizowaliby o ten sam wiersz.
Chcieliśmy sprawdzić, ile da się osiągnąć zwykłymi zapisami i odczytami. Ceną jest czekanie,
założenie o zsynchronizowanych zegarach i ograniczenia z punktu 5. Wydajności LWT nie
mierzyliśmy, więc nie twierdzimy, że nasze rozwiązanie jest szybsze.

## 4. Wyniki

Trzy węzły Cassandry 4.1.12 w Dockerze na jednym komputerze (AMD Ryzen 7 250, 29 GB RAM),
22.12.2026. **Anomalia** to przyjęta oferta, która łamie zasadę 1 lub 2 ze wprowadzenia.

### Duże obciążenie

`python stress.py`: 20 wątków po 100 żądań, 5 aukcji, 3 przebiegi.

| Tryb | Przyjęte oferty | Anomalie | Mediana czasu |
| --- | --- | --- | --- |
| naiwny | 1906–1922 | 44–45% | 7–9 ms |
| sprawdzenie | 686–689 | 0% | 12–13 ms |
| sprawdzenie + czekanie | 72–91 | 0% | 64 ms |

Poprawność kosztuje: wersja z czekaniem przyjmuje dużo mniej ofert, bo w czasie `delay` o tę
samą aukcję walczy wiele osób, a wygrywa jedna. Test celowo tworzy taką konkurencję.

### Lagi

`python stress.py --lag 10`: na jednym komputerze zapisy rzadko się spóźniają, więc co dziesiąty
sztucznie opóźniamy o 20–45 ms. W 5 przebiegach:

- **sprawdzenie:** w trzech przebiegach dwie osoby usłyszały „prowadzisz" przy tej samej kwocie
  (1, 1 i 4 razy), a jedna aukcja miała zły wynik. To luka opisana w punkcie 3,
- **sprawdzenie + czekanie:** ani jednej anomalii.

### Awarie i partycja w trakcie licytacji

`python awaria.py`: tryb z czekaniem, 20 wątków po 200 żądań, każdy scenariusz 2 razy. Nigdzie
nie było anomalii, złego wyniku ani błędu.

| Awaria | Wycofane oferty | Co się działo |
| --- | --- | --- |
| 1 węzeł zawieszony na 4 s | 248 i 263 | licytacja trwała dalej, najdłuższa odpowiedź 0,3 s |
| 1 węzeł odcięty od sieci na 12 s | 780 i 806 | licytacja trwała dalej, najdłuższa odpowiedź 0,4 s |
| 1 węzeł ubity | 0 i 1 | licytacja trwała dalej |
| 2 węzły zawieszone na 8 s | 3 i 2 | licytacja stała ok. 8 s i aukcje się zakończyły, z poprawnym wynikiem |

Osobno sprawdziliśmy podział sieci z klientami po obu stronach. Regułami `iptables` oddzieliliśmy
na 12 s `cassandra3` i jednego klienta od reszty, a obaj klienci licytowali w tych samych
aukcjach (2 przebiegi). Strona z dwoma węzłami licytowała dalej. Strona z jednym węzłem czekała
do powrotu sieci i nikt po niej nie usłyszał „prowadzisz". Anomalii nie było. Przy partycji
wybieramy więc spójność kosztem dostępności po stronie mniejszości.

## 5. Ograniczenia

- Spóźniona oferta jest przez chwilę widoczna, zanim zostanie wycofana. Ktoś może w tym czasie
  usłyszeć „ktoś był szybszy", a potem jednak wygrać. Pełne rozwiązanie wymagałoby LWT.
- Jeśli większość węzłów nie działa dłużej niż czas aukcji, aukcja się kończy. Nie
  przedłużamy jej.
- Zegary mierzymy raz, przy starcie. Zmiana czasu na większości węzłów w trakcie pracy
  może zepsuć wyniki.
- Wszyscy klienci muszą używać tego samego `delay`. Za krótki powoduje dużo wycofanych ofert,
  za długi spowalnia licytację.
- Wycofana oferta przez chwilę wygląda jak zwykła i ktoś może ją przebić. Jeśli przez cały czas
  aukcji docierają tylko spóźnione oferty, aukcja może trwać dłużej, niż powinna. Widzieliśmy to
  raz, w teście partycji przed zmianą kolejności pytania węzłów. W powyższych wynikach nie
  wystąpiło, ale algorytm tego nie wyklucza, a `analyze.py` tego nie liczy.
- Wszystkie testy odbyły się na jednym komputerze, więc klienci mieli wspólny zegar i bardzo
  szybką sieć.
