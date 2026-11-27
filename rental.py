import re
import sqlite3
from contextlib import contextmanager
from datetime import date, timedelta


class RentalError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def parse_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise RentalError("Dates must use YYYY-MM-DD without a time.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise RentalError("Invalid calendar date.") from None


def interval(pickup, return_date):
    days = (parse_date(return_date) - parse_date(pickup)).days
    if days < 1:
        raise RentalError("Return must be later than pickup (minimum one day).")
    return days


class RentalStore:
    def __init__(self, path):
        self.path = str(path)
        with self.connection() as database:
            database.executescript("""
                CREATE TABLE IF NOT EXISTS items (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    daily_rate_cents INTEGER NOT NULL CHECK(daily_rate_cents BETWEEN 1 AND 100000000)
                );
                CREATE TABLE IF NOT EXISTS bookings (
                    id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id),
                    pickup TEXT NOT NULL, return_date TEXT NOT NULL CHECK(return_date > pickup),
                    days INTEGER NOT NULL CHECK(days > 0), daily_rate_cents INTEGER NOT NULL,
                    total_cents INTEGER NOT NULL CHECK(total_cents = days * daily_rate_cents),
                    status TEXT NOT NULL CHECK(status IN ('pending', 'approved'))
                );
                CREATE TABLE IF NOT EXISTS blocks (
                    id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id),
                    pickup TEXT NOT NULL, return_date TEXT NOT NULL CHECK(return_date > pickup)
                );
                CREATE INDEX IF NOT EXISTS booking_availability ON bookings(item_id, status, pickup, return_date);
                CREATE INDEX IF NOT EXISTS block_availability ON blocks(item_id, pickup, return_date);
            """)

    @contextmanager
    def connection(self, write=False):
        database = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        database.row_factory = sqlite3.Row
        database.execute("PRAGMA foreign_keys = ON")
        try:
            database.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield database
            database.commit()
        except BaseException:
            database.rollback()
            raise
        finally:
            database.close()

    def add_item(self, name, daily_rate_cents):
        if not isinstance(name, str) or not name.strip():
            raise RentalError("Item name is required.")
        if type(daily_rate_cents) is not int or not 1 <= daily_rate_cents <= 100000000:
            raise RentalError("Rate must be integer USD cents between 1 and 100000000.")
        with self.connection(write=True) as database:
            return database.execute("INSERT INTO items(name, daily_rate_cents) VALUES (?, ?)",
                                    (name, daily_rate_cents)).lastrowid

    def items(self):
        with self.connection() as database:
            return [dict(row) for row in database.execute("SELECT * FROM items ORDER BY id")]

    def item(self, database, item_id):
        row = database.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise RentalError("Item not found.", 404)
        return row

    def available(self, database, item_id, pickup, return_date, exclude_id=None):
        booking = database.execute(
            "SELECT 1 FROM bookings WHERE item_id = ? AND status = 'approved' "
            "AND pickup < ? AND ? < return_date AND (? IS NULL OR id != ?) LIMIT 1",
            (item_id, return_date, pickup, exclude_id, exclude_id),
        ).fetchone()
        block = database.execute(
            "SELECT 1 FROM blocks WHERE item_id = ? AND pickup < ? AND ? < return_date LIMIT 1",
            (item_id, return_date, pickup),
        ).fetchone()
        if booking or block:
            raise RentalError("Dates overlap an approved booking or admin block.", 409)

    def price(self, days, rate):
        total = days * rate
        return {"days": days, "daily_rate_cents": rate, "total_cents": total,
                "total": f"{total // 100}.{total % 100:02d}", "currency": "USD"}

    def quote(self, item_id, pickup, return_date):
        days = interval(pickup, return_date)
        with self.connection() as database:
            item = self.item(database, item_id)
            self.available(database, item_id, pickup, return_date)
            return self.price(days, item["daily_rate_cents"])

    def request(self, item_id, pickup, return_date):
        days = interval(pickup, return_date)
        with self.connection(write=True) as database:
            item = self.item(database, item_id)
            self.available(database, item_id, pickup, return_date)
            rate = item["daily_rate_cents"]
            booking_id = database.execute(
                "INSERT INTO bookings(item_id, pickup, return_date, days, daily_rate_cents, total_cents, status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending')",
                (item_id, pickup, return_date, days, rate, days * rate),
            ).lastrowid
            return self.booking(database, booking_id)

    def booking(self, database, booking_id):
        row = database.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
        if row is None:
            raise RentalError("Booking not found.", 404)
        return dict(row) | self.price(row["days"], row["daily_rate_cents"])

    def approve(self, booking_id):
        with self.connection(write=True) as database:
            booking = self.booking(database, booking_id)
            self.available(database, booking["item_id"], booking["pickup"], booking["return_date"], booking_id)
            database.execute("UPDATE bookings SET status = 'approved' WHERE id = ?", (booking_id,))
            return self.booking(database, booking_id)

    def edit_booking(self, booking_id, pickup, return_date):
        days = interval(pickup, return_date)
        with self.connection(write=True) as database:
            booking = self.booking(database, booking_id)
            self.available(database, booking["item_id"], pickup, return_date, booking_id)
            database.execute(
                "UPDATE bookings SET pickup = ?, return_date = ?, days = ?, total_cents = ? WHERE id = ?",
                (pickup, return_date, days, days * booking["daily_rate_cents"], booking_id),
            )
            return self.booking(database, booking_id)

    def block(self, item_id, pickup, return_date=None):
        if return_date is None:
            try:
                return_date = (parse_date(pickup) + timedelta(days=1)).isoformat()
            except OverflowError:
                raise RentalError("Blocked day exceeds the supported date range.") from None
        interval(pickup, return_date)
        with self.connection(write=True) as database:
            self.item(database, item_id)
            self.available(database, item_id, pickup, return_date)
            block_id = database.execute(
                "INSERT INTO blocks(item_id, pickup, return_date) VALUES (?, ?, ?)",
                (item_id, pickup, return_date),
            ).lastrowid
            return {"id": block_id, "item_id": item_id, "pickup": pickup, "return_date": return_date}
