import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from rental import RentalError, RentalStore, interval
from server import make_server


def approval_worker(path, booking_id, barrier, results):
    store = RentalStore(path)
    barrier.wait(timeout=15)
    try:
        store.approve(booking_id)
        results.put(200)
    except RentalError as error:
        results.put(error.status)


class RentalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "test.sqlite3"
        self.store = RentalStore(self.path)
        self.item = self.store.add_item("Bike", 2550)

    def request(self, pickup="2027-01-10", return_date="2027-01-13"):
        return self.store.request(self.item, pickup, return_date)

    def assert_conflict(self, action):
        with self.assertRaises(RentalError) as caught:
            action()
        self.assertEqual(caught.exception.status, 409)

    def test_invalid_dates_write_nothing(self):
        for pickup, return_date in [(None, None), ("", "2027-01-11"),
                ("2027-1-10", "2027-01-11"), ("2027-02-29", "2027-03-02"),
                ("2027-01-10T00:00:00Z", "2027-01-11"), (123, "2027-01-11"),
                ("2027-01-10", "2027-01-10"), ("2027-01-11", "2027-01-10"),
                ("0000-01-01", "2027-01-11"), ("2027-01-10", "2027-13-01")]:
            with self.subTest(pickup=pickup, return_date=return_date):
                with self.assertRaises(RentalError):
                    self.request(pickup, return_date)
        with self.store.connection() as database:
            self.assertEqual(database.execute("SELECT count(*) FROM bookings").fetchone()[0], 0)

    def test_duration_and_exact_price(self):
        for pickup, return_date, days in [("2027-01-10", "2027-01-11", 1),
                ("2027-01-10", "2027-01-13", 3), ("2028-02-28", "2028-03-01", 2),
                ("2027-12-31", "2028-01-01", 1), ("2027-01-31", "2027-02-01", 1),
                ("2027-03-13", "2027-03-15", 2), ("2027-11-06", "2027-11-08", 2)]:
            with self.subTest(pickup=pickup):
                quote = self.store.quote(self.item, pickup, return_date)
                self.assertEqual(quote["days"], days)
                self.assertEqual(quote["total_cents"], days * 2550)
        self.assertEqual(self.request()["total"], "76.50")
        self.assertEqual(self.request(return_date="2027-01-11")["total"], "25.50")

    def test_runtime_timezones(self):
        code = "from rental import interval; assert interval('2028-02-28','2028-03-01') == 2; assert interval('2027-03-13','2027-03-15') == 2"
        for timezone in ["UTC", "America/New_York", "Europe/Berlin", "Pacific/Auckland"]:
            subprocess.run([sys.executable, "-c", code], check=True,
                           env=dict(os.environ, TZ=timezone), cwd=Path(__file__).parent)

    def test_overlap_shapes_and_turnover(self):
        self.store.approve(self.request()["id"])
        for pickup, return_date in [("2027-01-10", "2027-01-13"), ("2027-01-09", "2027-01-11"),
                ("2027-01-12", "2027-01-14"), ("2027-01-11", "2027-01-12"),
                ("2027-01-09", "2027-01-14")]:
            self.assert_conflict(lambda: self.request(pickup, return_date))
        self.store.approve(self.request("2027-01-09", "2027-01-10")["id"])
        self.store.approve(self.request("2027-01-13", "2027-01-14")["id"])

    def test_pending_does_not_hold_and_approval_rechecks(self):
        first, second = self.request(), self.request()
        self.store.quote(self.item, "2027-01-10", "2027-01-13")
        self.store.approve(first["id"])
        self.assert_conflict(lambda: self.store.approve(second["id"]))
        with self.store.connection() as database:
            self.assertEqual(self.store.booking(database, second["id"])["status"], "pending")

    def test_full_day_and_range_blocks(self):
        booking = self.request()
        self.store.block(self.item, "2027-01-11")
        self.assert_conflict(lambda: self.store.approve(booking["id"]))
        self.assert_conflict(lambda: self.request())
        self.request("2027-01-10", "2027-01-11")
        self.request("2027-01-12", "2027-01-13")
        self.store.block(self.item, "2027-02-10", "2027-02-13")
        self.assert_conflict(lambda: self.request("2027-02-11", "2027-02-12"))
        with self.assertRaises(RentalError):
            self.store.block(self.item, "9999-12-31")

    def test_item_isolation(self):
        other = self.store.add_item("Kayak", 1000)
        self.store.approve(self.request()["id"])
        self.store.block(self.item, "2027-01-14")
        self.store.approve(self.store.request(other, "2027-01-10", "2027-01-15")["id"])

    def test_rate_lock_and_past_policy(self):
        booking = self.request("2000-01-01", "2000-01-02")
        with self.store.connection(write=True) as database:
            database.execute("UPDATE items SET daily_rate_cents = 9999 WHERE id = ?", (self.item,))
        self.assertEqual(self.store.approve(booking["id"])["total_cents"], 2550)
        self.assertEqual(self.store.edit_booking(booking["id"], "2000-01-01", "2000-01-04")["total_cents"], 7650)
        self.assertEqual(self.request()["daily_rate_cents"], 9999)
        for rate in [0, -1, 25.5, True, "2550", 100000001]:
            with self.assertRaises(RentalError):
                self.store.add_item("Invalid", rate)

    def race(self, first, second):
        barrier = threading.Barrier(2)
        def execute(action):
            barrier.wait(timeout=10)
            try:
                action()
                return 200
            except RentalError as error:
                return error.status
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(execute, action) for action in [first, second]]
            self.assertEqual(sorted(future.result(timeout=35) for future in futures), [200, 409])

    def test_concurrent_approval_processes(self):
        first, second = self.request(), self.request()
        context = multiprocessing.get_context("spawn")
        barrier, results = context.Barrier(2), context.Queue()
        workers = [context.Process(target=approval_worker, args=(self.path, booking["id"], barrier, results))
                   for booking in [first, second]]
        try:
            for worker in workers:
                worker.start()
            self.assertEqual(sorted(results.get(timeout=35) for _ in workers), [200, 409])
            for worker in workers:
                worker.join(timeout=10)
                self.assertEqual(worker.exitcode, 0)
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join()
            results.close()
        with self.store.connection() as database:
            self.assertEqual(database.execute("SELECT count(*) FROM bookings WHERE status = 'approved'").fetchone()[0], 1)

    def test_approval_races_block(self):
        booking = self.request()
        self.race(lambda: self.store.approve(booking["id"]),
                  lambda: self.store.block(self.item, "2027-01-11"))
        with self.store.connection() as database:
            approved = database.execute("SELECT count(*) FROM bookings WHERE status = 'approved'").fetchone()[0]
            blocked = database.execute("SELECT count(*) FROM blocks").fetchone()[0]
            self.assertEqual(approved + blocked, 1)

    def test_approval_races_booking_edit(self):
        existing = self.request("2027-02-01", "2027-02-02")
        self.store.approve(existing["id"])
        pending = self.request()
        self.race(lambda: self.store.approve(pending["id"]),
                  lambda: self.store.edit_booking(existing["id"], "2027-01-11", "2027-01-12"))
        with self.store.connection() as database:
            overlaps = database.execute("SELECT count(*) FROM bookings first JOIN bookings second "
                "ON first.id < second.id AND first.item_id = second.item_id "
                "AND first.pickup < second.return_date AND second.pickup < first.return_date "
                "WHERE first.status = 'approved' AND second.status = 'approved'").fetchone()[0]
            self.assertEqual(overlaps, 0)

    def test_block_races_edit_and_failed_edit_rolls_back(self):
        booking = self.request("2027-02-01", "2027-02-02")
        self.store.approve(booking["id"])
        self.race(lambda: self.store.block(self.item, "2027-01-11"),
                  lambda: self.store.edit_booking(booking["id"], "2027-01-11", "2027-01-12"))
        self.store.block(self.item, "2027-03-01")
        with self.store.connection() as database:
            before = self.store.booking(database, booking["id"])
        self.assert_conflict(lambda: self.store.edit_booking(booking["id"], "2027-03-01", "2027-03-04"))
        with self.store.connection() as database:
            self.assertEqual(before, self.store.booking(database, booking["id"]))


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = RentalStore(Path(self.temp.name) / "http.sqlite3")
        self.item = self.store.add_item("Bike", 2550)
        self.server = make_server(self.store, ("127.0.0.1", 0), "test-secret")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:" + str(self.server.server_port)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def post(self, path, payload, admin=False):
        headers = {"Content-Type": "application/json"}
        if admin:
            headers["Authorization"] = "Bearer test-secret"
        request = Request(self.base + path, data=json.dumps(payload).encode(), headers=headers)
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def test_server_rejects_invalid_and_ignores_tampered_prices(self):
        payload = {"item_id": self.item, "pickup": "2027-01-10", "return_date": "2027-01-13",
                   "days": 1, "daily_rate_cents": 1, "total_cents": 1, "status": "approved"}
        status, booking = self.post("/api/requests", payload)
        self.assertEqual(status, 200)
        self.assertEqual((booking["days"], booking["total_cents"], booking["status"]), (3, 7650, "pending"))
        for bad in [{}, [], dict(payload, pickup="2027-02-30"), dict(payload, item_id=True),
                    dict(payload, item_id=10**30)]:
            self.assertEqual(self.post("/api/requests", bad)[0], 400)
        self.assertEqual(self.post("/api/admin/bookings/1/approve", {})[0], 401)
        self.assertEqual(self.post("/api/admin/bookings/1/approve", {}, True)[0], 200)
        self.assertEqual(self.post("/api/quote", payload)[0], 409)
        self.assertEqual(self.post("/api/admin/blocks", {"item_id": self.item, "pickup": "2027-02-01"}, True)[0], 200)
        self.assertEqual(self.post("/api/admin/bookings/1/edit", {"pickup": "2027-02-01", "return_date": "2027-02-02"}, True)[0], 409)
        with urlopen(self.base + "/") as response:
            self.assertIn(b"/api/quote", response.read())
        with urlopen(self.base + "/api/items") as response:
            self.assertEqual(json.load(response)[0]["id"], self.item)


if __name__ == "__main__":
    unittest.main()
