"""GUI w przeglądarce: python gui.py, potem http://localhost:8000

Serwer z biblioteki standardowej. Strona jest w index.html i co sekundę pyta o stan.
"""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from common import (DB_ERRORS, add_connection_args, connect, describe_all, find_auction,
                    new_auction, place_bid)

PAGE = Path(__file__).with_name("index.html")


class Handler(BaseHTTPRequestHandler):
    store = None  # ustawia make_server

    def do_GET(self):
        if self.path.partition("?")[0] == "/":
            self.send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/state":
            self.reply(lambda: {
                "nodes": [{"address": address, "up": up} for address, up in self.store.nodes()],
                "auctions": describe_all(self.store)})
        elif self.path.startswith("/api/bids/"):
            auction_id = self.path.removeprefix("/api/bids/")
            self.reply(lambda: [
                {"amount": bid.price, "user": bid.leader, "at": bid.bid_at}
                for bid in self.store.read_bids(find_auction(self.store, auction_id))])
        else:
            self.send_error(404)

    def do_POST(self):
        actions = {"/api/auctions": self.create, "/api/bid": self.bid}
        if self.path not in actions:
            self.send_error(404)
        # Inna strona nie wyśle takiego nagłówka bez zgody serwera (CORS).
        elif self.headers.get_content_type() != "application/json":
            self.send_error(415)
        else:
            self.reply(actions[self.path])

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 10_000:
            raise ValueError("Za duże żądanie")
        data = json.loads(self.rfile.read(length))
        if not isinstance(data, dict):
            raise ValueError("Złe żądanie")
        return data

    def create(self):
        data = self.body()
        auction = new_auction(self.store, data.get("name"), data.get("start"),
                              data.get("step"), data.get("timeout"))
        return {"id": str(auction.id)}

    def bid(self):
        data = self.body()
        auction = find_auction(self.store, data.get("auction"))
        decision, message = place_bid(self.store, auction, data.get("user"), data.get("amount"))
        return {"decision": decision, "message": message}

    def reply(self, action):
        try:
            code, result = 200, action()
        except ValueError as error:
            code, result = 400, {"error": str(error)}
        except DB_ERRORS as error:
            code, result = 503, {"error": f"Baza nie odpowiada ({type(error).__name__})"}
        self.send(code, json.dumps(result).encode(), "application/json")

    def send(self, code, content, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def log_request(self, code="-", size="-"):
        pass  # strona pyta co sekundę, więc zwykłe żądania tylko zaśmiecałyby konsolę


def make_server(store, host, port):
    handler = type("BoundHandler", (Handler,), {"store": store})
    return ThreadingHTTPServer((host, port), handler)


def main():
    parser = argparse.ArgumentParser(description="GUI aukcji w przeglądarce")
    parser.add_argument("--listen", default="127.0.0.1", help="0.0.0.0 = dostęp z innych komputerów")
    parser.add_argument("--port", type=int, default=8000)
    add_connection_args(parser)
    args = parser.parse_args()

    store = connect(args)
    server = make_server(store, args.listen, args.port)
    print(f"GUI działa: http://localhost:{args.port}  (Ctrl+C kończy)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        store.close()


if __name__ == "__main__":
    main()
