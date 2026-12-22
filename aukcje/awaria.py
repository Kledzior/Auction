"""Stress test z awarią węzłów w trakcie licytacji. Uruchamiać na komputerze z Dockerem:

python awaria.py pause cassandra3 --seconds 4              węzeł zawiesza się na 4 s
python awaria.py pause cassandra2 cassandra3 --seconds 8   nie ma większości
python awaria.py kill cassandra3                           węzeł pada, wstaje po teście

Zawieszony węzeł (pause) milczy, tak jak przy partycji sieci. Ubity (kill) zrywa
połączenia, więc sterownik od razu wie, że go nie ma.
"""

import argparse
import subprocess
import time


def compose(*args):
    subprocess.run(["docker", "compose", *args], check=True)


def main():
    parser = argparse.ArgumentParser(description="Stress test z awarią węzłów")
    parser.add_argument("action", choices=["pause", "kill"])
    parser.add_argument("nodes", nargs="+", metavar="WĘZEŁ")
    parser.add_argument("--seconds", type=float, default=4, help="ile trwa zawieszenie")
    parser.add_argument("--after", type=float, default=1.5, help="ile sekund od startu testu")
    parser.add_argument("--mode", default="sprawdzenie+czekanie")
    parser.add_argument("--requests", default="200", help="żądań na wątek")
    args = parser.parse_args()

    compose("up", "-d", "--wait", "cassandra1", "cassandra2", "cassandra3")
    stress = subprocess.Popen(
        ["docker", "compose", "run", "--rm", "-T", "app", "python", "stress.py",
         "--modes", args.mode, "--requests", args.requests, "--logs", "logs/awaria"],
        stdout=subprocess.PIPE, text=True, encoding="utf-8")
    for line in stress.stdout:
        print(line, end="", flush=True)
        if line.startswith("Test:"):  # stress.py właśnie zaczyna licytację
            break
    time.sleep(args.after)
    if stress.poll() is not None:
        raise SystemExit("Test skończył się przed awarią")
    print(f"Awaria: {args.action} {' '.join(args.nodes)}", flush=True)
    try:
        compose(args.action, *args.nodes)
        if args.action == "pause":
            time.sleep(args.seconds)
            compose("unpause", *args.nodes)
            print("Węzły wróciły", flush=True)
        print(stress.stdout.read(), end="")
        stress.wait()
    finally:
        if args.action == "pause":
            subprocess.run(["docker", "compose", "unpause", *args.nodes], capture_output=True)
        else:
            compose("up", "-d", "--wait", *args.nodes)


if __name__ == "__main__":
    main()
