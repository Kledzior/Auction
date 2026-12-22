"""Stress test z awarią węzłów w trakcie licytacji. Uruchamiać na komputerze z Dockerem:

python awaria.py pause cassandra3 --seconds 4              węzeł zawiesza się na 4 s
python awaria.py pause cassandra2 cassandra3 --seconds 8   nie ma większości
python awaria.py disconnect cassandra3 --seconds 12        partycja: węzeł odcięty od sieci
python awaria.py kill cassandra3                           węzeł pada, wstaje po teście
"""

import argparse
import subprocess
import time


def docker(*args):
    subprocess.run(["docker", *args], check=True)


def start_nodes(*nodes):
    """Po awarii Docker jeszcze do 10 s uważa węzeł za chory i --wait od razu się poddaje."""
    for attempt in range(5):
        try:
            return docker("compose", "up", "-d", "--wait", *nodes)
        except subprocess.CalledProcessError:
            if attempt == 4:
                raise
            time.sleep(4)


def damage(action, nodes):
    if action == "disconnect":
        for node in nodes:
            docker("network", "disconnect", "aukcje_default", f"aukcje-{node}-1")
    else:
        docker("compose", action, *nodes)


def repair(action, nodes):
    if action == "disconnect":
        for node in nodes:
            docker("network", "connect", "--alias", node, "aukcje_default", f"aukcje-{node}-1")
    elif action == "pause":
        docker("compose", "unpause", *nodes)
    else:
        start_nodes(*nodes)


def main():
    parser = argparse.ArgumentParser(description="Stress test z awarią węzłów")
    parser.add_argument("action", choices=["pause", "disconnect", "kill"])
    parser.add_argument("nodes", nargs="+", metavar="WĘZEŁ")
    parser.add_argument("--seconds", type=float, default=4, help="ile trwa awaria (nie dla kill)")
    parser.add_argument("--after", type=float, default=1.5, help="ile sekund od startu testu")
    parser.add_argument("--mode", default="sprawdzenie+czekanie")
    parser.add_argument("--requests", default="200", help="żądań na wątek")
    args = parser.parse_args()

    start_nodes("cassandra1", "cassandra2", "cassandra3")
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
        damage(args.action, args.nodes)
        if args.action == "kill":
            stress.wait()
        else:
            time.sleep(args.seconds)
    finally:
        repair(args.action, args.nodes)
        print("Węzły wróciły", flush=True)
    print(stress.stdout.read(), end="")


if __name__ == "__main__":
    main()
