"""Szuka anomalii w logach. Można uruchomić osobno: python analyze.py [katalog]

1. podwójne:   dwie osoby usłyszały "prowadzisz" przy tej samej kwocie
2. cofnięcia:  przyjęto ofertę niższą od takiej, którą potwierdzono, zanim
               ta w ogóle się zaczęła (ktoś nadpisał cenę w dół)
3. zły wynik:  po zakończeniu aukcji zwycięzca w bazie to nie jedyna osoba,
               której potwierdzono najwyższą ofertę
"""

import csv
import sys
from collections import defaultdict
from pathlib import Path

MODES = ["naiwny", "sprawdzenie", "sprawdzenie+czekanie"]


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def analyze(requests, results):
    accepted = defaultdict(list)
    for r in requests:
        if r["decision"] == "przyjeta":
            accepted[r["auction"]].append(
                (float(r["start"]), float(r["end"]), int(r["amount"]), r["user"]))

    double, regress, bad = 0, 0, 0
    for bids in accepted.values():
        by_end = sorted(bids, key=lambda bid: bid[1])
        doubles, seen = set(), set()
        for bid in by_end:
            if bid[2] in seen:
                doubles.add(bid)
            seen.add(bid[2])

        regressions, highest, done = set(), 0, 0
        for bid in sorted(bids):  # według czasu rozpoczęcia
            while by_end[done][1] <= bid[0]:
                highest = max(highest, by_end[done][2])
                done += 1
            if bid[2] < highest:
                regressions.add(bid)

        double += len(doubles)
        regress += len(regressions)
        bad += len(doubles | regressions)

    wrong = 0
    for result in results:
        bids = accepted[result["auction"]]
        top = max((bid[2] for bid in bids), default=None)
        winners = [bid[3] for bid in bids if bid[2] == top]
        expected = [result["leader"]] if result["leader"] else []
        if winners != expected or (top is not None and top != int(result["price"])):
            wrong += 1

    total = sum(len(bids) for bids in accepted.values())
    times = sorted(float(r["end"]) - float(r["start"])
                   for r in requests if r["decision"] in ("przyjeta", "odrzucona"))
    return {
        "zadania": len(requests),
        "przyjete": total,
        "podwojne": double,
        "cofniecia": regress,
        "anomalie_proc": round(100 * bad / total, 2) if total else 0,
        "zly_wynik": f"{wrong}/{len(results)}",
        "mediana_ms": round(1000 * times[len(times) // 2], 1) if times else 0,
        "wycofane": sum(r["decision"] == "wycofana" for r in requests),
        "niepewne": sum(r["decision"] == "niepewna" for r in requests),
        "bledy": sum(r["decision"] == "blad" for r in requests),
    }


def summarize(directory):
    directory = Path(directory)
    rows = []
    for mode in MODES:
        if (directory / f"{mode}.csv").exists():
            stats = analyze(read_csv(directory / f"{mode}.csv"),
                            read_csv(directory / f"{mode}_wyniki.csv"))
            rows.append({"tryb": mode, **stats})
    if not rows:
        sys.exit(f"Brak logów w katalogu {directory}, najpierw uruchom stress.py")

    widths = {key: max(len(key), *(len(str(row[key])) for row in rows)) for key in rows[0]}
    for row in [dict(zip(widths, widths)), *rows]:
        print("  ".join(str(row[key]).ljust(width) for key, width in widths.items()))
    with open(directory / "podsumowanie.csv", "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    summarize(sys.argv[1] if len(sys.argv) > 1 else "logs")
