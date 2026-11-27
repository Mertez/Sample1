import argparse
import hmac
import json
import os
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from rental import RentalError, RentalStore


def make_server(store, address=("127.0.0.1", 8000), admin_token=""):
    class Handler(BaseHTTPRequestHandler):
        def send(self, status, payload, content_type="application/json"):
            body = json.dumps(payload).encode() if content_type == "application/json" else payload
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                self.send(200, Path(__file__).with_name("index.html").read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/items":
                self.send(200, store.items())
            else:
                self.send(404, {"error": "Not found."})

        def do_POST(self):
            try:
                if self.path.startswith("/api/admin/"):
                    supplied = self.headers.get("Authorization", "")
                    if not admin_token or not hmac.compare_digest(supplied.encode(), ("Bearer " + admin_token).encode()):
                        raise RentalError("Admin authorization required.", 401)
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    raise RentalError("Invalid content length.") from None
                if not 0 < length <= 16384:
                    raise RentalError("JSON body required (maximum 16384 bytes).")
                try:
                    body = json.loads(self.rfile.read(length))
                except (ValueError, UnicodeError):
                    raise RentalError("Invalid JSON body.") from None
                if not isinstance(body, dict):
                    raise RentalError("JSON body must be an object.")
                pickup, return_date = body.get("pickup"), body.get("return_date")
                if self.path in ("/api/quote", "/api/requests", "/api/admin/blocks"):
                    item_id = body.get("item_id")
                    if type(item_id) is not int or not 1 <= item_id <= 9223372036854775807:
                        raise RentalError("item_id must be a positive 64-bit integer.")
                    if self.path == "/api/quote":
                        result = store.quote(item_id, pickup, return_date)
                    elif self.path == "/api/requests":
                        result = store.request(item_id, pickup, return_date)
                    else:
                        if "return_date" in body and return_date is None:
                            raise RentalError("return_date cannot be null; omit it for a full-day block.")
                        result = store.block(item_id, pickup, return_date)
                elif self.path == "/api/admin/items":
                    result = {"id": store.add_item(body.get("name"), body.get("daily_rate_cents"))}
                else:
                    match = re.fullmatch(r"/api/admin/bookings/([1-9][0-9]*)/(approve|edit)", self.path)
                    if not match:
                        raise RentalError("Not found.", 404)
                    booking_id = int(match[1])
                    if booking_id > 9223372036854775807:
                        raise RentalError("Booking not found.", 404)
                    result = store.approve(booking_id) if match[2] == "approve" else store.edit_booking(booking_id, pickup, return_date)
                self.send(200, result)
            except RentalError as error:
                self.send(error.status, {"error": str(error)})
            except sqlite3.OperationalError:
                self.send(503, {"error": "Database temporarily unavailable; retry the request."})

    return ThreadingHTTPServer(address, Handler)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", default="rentals.sqlite3")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    server = make_server(RentalStore(args.database), ("127.0.0.1", args.port), os.environ.get("RENTAL_ADMIN_TOKEN", ""))
    print(f"Rental server: http://127.0.0.1:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
