# Konimbo

Konimbo is the store and the source of every commercial fact: the order, its lines, prices,
payment status, shipping method and notes. The warehouse keeps only what packing needs and
its own progress. Everything here comes from Konimbo's published API v1 documentation
(`https://api.konimbo.co.il/v1`); no undocumented endpoint is used.

## Calls

| Call | Used for |
| --- | --- |
| `GET /orders?status_option_title=…&created_at_min=…&attributes=…&page=…` | The import: one listing per warehouse status, newest first, paged by the `X-Pagination-Links` header. |
| `GET /orders/{id}?attributes=…` | Reading one order back: before a retried write, when looking for the Cargo shipment number. |
| `PUT /orders/{id}` with `{"order": {"statuses": [{"status_option_title", "username", "comment"}]}}` | Appending a status line. |
| `GET /items/{id}?attributes=id,title,images` | A product picture, a few per sync, cached. |

The token travels as the `token` query parameter, as Konimbo documents, so httpx's own request
log is turned off and the service never logs URLs. `attributes` always names the fields the
warehouse needs (`id, payment_status, name, email, phone, address, note, total_price,
status_option_title, created_at, items, upgrades, shipping, statuses`). Card details are
never requested.

## Statuses

Konimbo has no endpoint that lists a store's status options. A status `PUT` with a title the
store knows changes the order's state; any other title only adds a line to its history.

- **Categories are statuses.** The warehouse reads orders in five statuses: awaiting inventory,
  consolidation, urgent, pickup points and the regular "new order" statuses. Their exact names
  are settings, changed at runtime on the settings screen (admin). The screen offers the names
  the service has seen on imported orders, and *Learn the store's statuses* reads recent orders
  to find more (one or a few requests).
- **What the warehouse writes.**
  - *Preparing* (optional): when packing starts, so the office sees the warehouse has it.
  - *Transmit*: the status whose change makes Konimbo's Cargo integration send the order to
    Cargo, set on claim, on completion, or never (see [cargo-and-labels.md](cargo-and-labels.md)).
  - *Awaiting pickup* (`ממתין לאיסוף`): once the label is printed. The order is completed when
    the next import sees this status.
  - *Awaiting inventory* (`ממתין למלאי`): when an employee reports missing stock and leaves the
    order.
  - *Warehouse note* (`הערת מחסן`): a title that must **not** be one of the store's statuses,
    so appending it only adds a line to the history. Skip reasons and missing items are written
    as its comment.
- Every comment the service writes ends with a short tag made from the job's key (`[מחסן #…]`). A retried write first
  reads the order and looks for the marker, so a write whose answer was lost is not repeated.
- Writes to one order run in order, one at a time.

## The import

Every `sync_interval_seconds` (default 120) the worker reads each warehouse status, for orders
created in the last `import_days` (default 21):

- A new order becomes a fulfillment in its category, with its lines and its notes: the
  customer's order note and the comments the office wrote in the order history, each split
  into packing notes (to confirm) and delivery notes (for the courier).
- A known order is updated from Konimbo. Packing progress and confirmations stay here. A line
  that changed while being packed is flagged for the employee.
- If the office moves an order between categories, the queue follows. If it moves it to
  awaiting inventory, the order leaves the queue; moving it back means the stock arrived.
- An order that left every warehouse status before packing started leaves the queue; one that
  is being packed is flagged for the employee instead.
- A failed payment keeps an order out of the queue. With `konimbo_paid_statuses` set, an order
  whose payment status is not in the list goes to review.
- Duplicate orders (same customer, same items, close in time) are grouped and wait for a
  person to decide; nothing is merged automatically, and a matching phone alone is never
  enough.

## Rate budget

Konimbo allows 100 requests per 10 minutes per token. The client keeps its own sliding window
(`konimbo_request_budget`, default 70), reads Konimbo's rate headers when present, and stops
for the rest of the window on a 429. Product pictures are fetched only while at least 10
requests are left. The import status on the screen shows the requests left.

## Test mode

Until `TEVA_KONIMBO_WRITES=true`, live mode reads Konimbo but writes nothing: each status
or note job is recorded as *test mode* and finished without a request, and the screen says so.

## The mock store

`teva_delivery.mock_konimbo` is a small HTTP service that answers the four calls above, and
nothing else, with invented orders kept in a JSON file. In live mode the service runs it next
to Konimbo (`TEVA_KONIMBO_MOCK_URL`), end to end through the real Konimbo client: the import
with its paging and rate headers, the status writes, their read-back, and the shipment number.
No real order is read or written.

**Next to Konimbo, never mixed.** The mock store has its own database
(`TEVA_KONIMBO_MOCK_DATABASE`, default `delivery_mock`), its own Konimbo client, services and
worker (`services/stores.py`), and its writes are always on. It never reaches Cargo or the
label printer: its shipment numbers are invented, and a label fetched for one would be a real
customer's. The screens serve one store at a time. An admin switches them on the settings
screen (`PUT /api/v1/store` with `{"store": "konimbo"}` or `{"store": "mock"}`); the choice is
kept in Konimbo's database, the switch is audited, and every open screen refetches at once.
With no choice recorded, the screens serve Konimbo when `TEVA_KONIMBO_TOKEN` is set, otherwise
the mock store. Both workers keep running, so a job of the other store still finishes against
its own store. `GET /api/v1/info` answers `store` (the one served now), `konimbo` and
`konimbo_mock` (each store's readiness) and `store_switch`; every warehouse screen shows which
store it serves.

- **Orders.** It starts with the demo orders (20001 and up) and adds invented ones from 30001
  (`add`): customers with `example.com` addresses and `05x-00001xx` phones, the demo products,
  packing and delivery notes, and a mix of the categories.
- **Statuses.** A status whose title is one of the store's options (`KONIMBO_MOCK_STATUSES`,
  by default the names the service starts with) changes the order's status; any other title,
  such as the warehouse note, only adds a history line, as in Konimbo.
- **Cargo.** Like the demo store, it plays Konimbo's Cargo integration: the first status in
  `KONIMBO_MOCK_CARGO_STATUSES` (by default `נשלח ל-Cargo` and `ממתין לאיסוף`) on an order
  that ships adds a history line by the user `Cargo` with a shipment number from 51000001.
  The wording of that line is our guess (`docs/open-questions.md`).
- **Limits.** The token must match (`KONIMBO_MOCK_TOKEN`), and 100 requests per ten minutes
  are allowed, with Konimbo's rate headers. A `PUT` takes only `{"order": {"statuses": […]}}`.
  Items have no pictures. The mock store never reaches Cargo, so the label step is skipped and
  the order goes straight to awaiting pickup.

```bash
KONIMBO_MOCK_TOKEN=any-value python -m teva_delivery.mock_konimbo serve --port 8100
python -m teva_delivery.mock_konimbo add 3                 # three new orders, as from the site
python -m teva_delivery.mock_konimbo add --status "מיוחדים דחופים"
python -m teva_delivery.mock_konimbo list                  # every order and its status
python -m teva_delivery.mock_konimbo show 20001            # what the warehouse wrote on it
python -m teva_delivery.mock_konimbo reset --extra 10      # start over
```

The orders live in `KONIMBO_MOCK_DATA` (by default `$TEVA_DATA_DIR/konimbo-mock.json`); the
commands and the server change it under a lock, side by side. `docs/operations.md` shows how a
deployment runs it.

**One store per database.** Order numbers of the demo store, the mock store and Konimbo can be
the same, and a status waiting for a test order would reach the real order with that number.
So the first import records which store the database belongs to (`demo`, `mock` or
`konimbo`), and the service refuses to import from or start against another one. The mock
store's database must differ from Konimbo's (`TEVA_KONIMBO_MOCK_DATABASE` and
`TEVA_POSTGRES_DATABASE`); with SQLite it is `delivery-mock.sqlite3`.
