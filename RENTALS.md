# Rental availability and pricing

This previously empty repository now includes a Python 3.11+ standard-library application, a SQLite persistence layer, a date-selection page, and executable tests. No third-party packages are required.

## Run locally

In PowerShell:

~~~powershell
$env:RENTAL_ADMIN_TOKEN = 'replace-with-a-long-random-secret'
python server.py
~~~

Open http://127.0.0.1:8000. The database defaults to rentals.sqlite3; override it with --database and the listening port with --port. No inventory is seeded automatically.

Add a rentable item from another terminal, using the same admin secret:

~~~powershell
$headers = @{ Authorization = "Bearer $env:RENTAL_ADMIN_TOKEN" }
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/admin/items -Headers $headers -ContentType application/json -Body '{"name":"Bike","daily_rate_cents":2550}'
~~~

The page checks availability and displays the server-calculated price, or submits a pending request. It never calculates the authoritative total. Quotes do not hold inventory.

## Explicit policy defaults

The original repository had no application or business policies to preserve. These defaults are implemented and tested, but require product confirmation before production:

- Each item represents exactly one rentable unit. Multiple units must have separate item IDs.
- Pickup and return are strict Gregorian YYYY-MM-DD dates (years 0001–9999), not timestamps. Return must be later than pickup. All calculations use calendar dates, never local timestamps.
- Rental days equal return minus pickup. Occupancy is [pickup, return); returning and starting on the same day is permitted.
- Past pickup dates are allowed. No business timezone or definition of today is needed under this policy.
- Currency is USD. Rates are positive integer cents, capped at 100000000 cents per day. Totals use exact integer multiplication; there are no fractional cents, rounding, taxes, discounts, or fees.
- The authoritative item rate is locked when the request is submitted. Approval and later date edits retain that rate. A later inventory-rate change affects only new quotes and requests.
- Approved bookings and admin blocks prevent conflicts on the same item. Pending requests do not hold dates, but submission must still be conflict-free at that instant.
- Admin blocks accept ranges, or a single full day when return_date is omitted. Single days map to [day, next day). The final supported date cannot be a single-day block because its end is unrepresentable.
- Admin blocks cannot overlap other blocks or approved bookings. Booking edits and block creation recheck availability. Block editing/deletion and booking cancellation are not exposed.

## HTTP API

All POST endpoints accept JSON objects. Dates use pickup and return_date. Client-supplied days, rates, totals, currency, or status are ignored for requests; the server owns these values.

| Method / path | Body / result |
| --- | --- |
| GET /api/items | Public inventory list with authoritative daily_rate_cents |
| POST /api/quote | item_id, pickup, return_date; returns days, rate, total_cents, decimal total, currency |
| POST /api/requests | Same fields; returns a pending booking with ID and locked price |
| POST /api/admin/items | name, daily_rate_cents; creates inventory |
| POST /api/admin/bookings/{id}/approve | Empty object; atomically rechecks availability and approves |
| POST /api/admin/bookings/{id}/edit | pickup, return_date; retains item, status and locked rate |
| POST /api/admin/blocks | item_id, pickup, optional return_date |

Administrative endpoints require Authorization: Bearer followed by RENTAL_ADMIN_TOKEN. If no token is configured, admin operations are disabled. Never embed this token in the public page.

Responses use 200 for successful operations, 400 for invalid input, 401 for missing/incorrect admin authorization, 404 for missing resources, 409 for availability conflicts, and 503 for SQLite operational failures. Error responses contain an error string. Invalid/conflicting transactions leave no partial writes.

Example approval (replace 1 with the returned request ID):

~~~powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/admin/bookings/1/approve -Headers $headers -ContentType application/json -Body '{}'
~~~

## Concurrency and deployment boundary

Every request insertion, approval, booking edit, and block creation uses a fresh SQLite connection and BEGIN IMMEDIATE. The writer lock is acquired before reading availability and retained until commit. Independent server threads/processes using the same database serialize these writes; a waiting writer checks the committed result of the preceding writer. SQLite waits up to 30 seconds for locks. Reads use a consistent transaction snapshot.

This guarantee applies to writes through RentalStore. Direct SQL modifications bypass business rules and are not a supported reservation interface. Keep the SQLite file local, protected, and shared by all application workers; separate database copies cannot coordinate availability.

This is a local runnable implementation, not a production hosting/authentication platform. The server binds only to loopback. Public deployment needs a production HTTP front end, HTTPS, user identity/access controls, abuse protection and an operational backup policy. Anonymous request submission and token-authenticated administrative operations are intentional scaffold boundaries.

## Verification

~~~powershell
python -m unittest -v
~~~

Tests cover malformed/missing/impossible dates and timestamps; zero/negative durations; exact one/multi-day pricing; month/year/leap/DST boundaries; adjacency and overlap shapes; item isolation; pending exclusion; approval rechecks; admin days/ranges; rate locking; past dates; tampered HTTP pricing; admin authorization; rollback; independent-process competing approvals; and persistence-level approval/block/edit races. Timezone subprocess checks set TZ, while date-only arithmetic itself is independent of the platform's timezone support.
