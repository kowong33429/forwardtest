"""Can this server reach Binance? Run it on a new host BEFORE deploying the real backend there.

Standard library only; needs no API key and no database, and never starts the trading engine.
Open the service URL (or read the logs): 200 = reachable, 451 = this host's location is blocked by Binance."""
import os
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

URLS = [
    "https://fapi.binance.com/fapi/v1/exchangeInfo",
    "https://api.binance.com/api/v3/time",
]


def status(url):
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError as e:
        return f"no connection ({type(e).__name__})"


RESULT = "\n".join(f"BINANCE {status(u)} {u}" for u in URLS) + "\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = RESULT.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    print(RESULT, flush=True)
    HTTPServer(("0.0.0.0", int(os.getenv("PORT", "10000"))), Handler).serve_forever()
