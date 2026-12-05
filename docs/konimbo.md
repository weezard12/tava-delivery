# Konimbo

Konimbo is the store and the source of every commercial fact: the order, its lines, prices,
payment status, shipping method and notes. The warehouse keeps only what packing needs and
its own progress. Everything here comes from Konimbo's published API v1 documentation
(`https://api.konimbo.co.il/v1`); no undocumented endpoint is used.

## Calls

| Call | Used for |
| --- | --- |
| `GET /orders?status_option_title=…&payment_status=…&attributes=…&page=…` | The import: one listing per stage status (with `payment_status` when every stage of that status takes paid orders only), every page using Konimbo's pagination headers, no date limit. A `404` ("No results found", as Konimbo documents) is an empty listing. |
| `GET /orders/{id}?attributes=…` | Reading one order back: before a retried write, when looking for the Cargo shipment number. |
| `PUT /orders/{id}` with `{"order": {"statuses": [{"status_option_title", "username", "comment"}]}}` | Appending a status line. |
| `GET /items/{id}?attributes=id,title,images` | A product picture for packing, a few per sync. |
| `GET /items?attributes=id,title,code,quantity,inventory,visible,images&sort_by=id&page=…` | The catalog, stock and product picture URLs, 20 products a page. |

The token travels as the `token` query parameter, as Konimbo documents, so httpx's own request
log is turned off and the service never logs URLs. `attributes` always names the fields the
warehouse needs (`id, payment_status, name, email, phone, address, note, total_price,
status_option_title, created_at, items, upgrades, shipping, statuses`). Card details are
never requested.

## Statuses

Konimbo has no endpoint that lists a store's status options. A status `PUT` with a title the
store knows changes the order's state; any other title only adds a line to its history.

- **The stages are the office's lists.** The office packs by going through six lists in
  Konimbo's admin, in this order, and the warehouse reads the same ones (the store owner's
  filters, 2026-12-04):

  | Stage | Status | Shipping method holds | Paid only |
  | --- | --- | --- | --- |
  | Awaiting inventory (ממתין למלאי) | `ממתין למלאי` | | no |
  | Consolidation (איחוד הזמנות) | `איחוד הזמנות` | | yes |
  | Urgent and special (מיוחדים דחופים) | `משלוחים דחופים/מיוחדים` | | no |
  | Pickup points (נקודות איסוף) | `הזמנה חדשה` | `נקודות` | yes |
  | Home courier (שליח עד הבית) | `הזמנה חדשה` | `שליח` | yes |
  | Self pickup (איסוף עצמי) | `הזמנה חדשה` | `איסוף עצמי בתיאום מראש בלבד` | no |

  The warehouse queue lists the stages in this order. It sorts consolidation and self-pickup
  by descending order number, urgent orders by phone number, and the other lists by ascending
  order number. The awaiting-inventory filter also shows orders the warehouse placed on hold.
  The queue shows the separate Konimbo counts from the last import that read every configured
  listing. These count store orders in the six stages. Warehouse counts count packing units,
  including local stock holds and duplicate decisions; safe-mode activity stays in that database.

  None of the lists has a date limit. The last three share a status and are told apart by the
  text the office types in the admin's search box; Konimbo's API has no search, so the service
  matches that text in the order's shipping method title (case, spacing and final letters
  ignored), and an order goes to the first stage that takes it. Paid means a payment status
  in `paid_statuses` (default `שולם`); an unpaid order of a paid stage is not imported, as the
  office's filter hides it, and `paid_categories` names those stages. A new order whose
  shipping method no stage names is left out and counted (`unmatched` on the import's card).
  The names, texts and paid stages are settings, changed at runtime on the settings screen
  (admin): stages may share a status only with different texts, and only the last of them may
  have none (it then takes whatever the others leave). The screen offers the status names the
  service has seen on imported orders, and *Learn the store's statuses* reads recent orders to
  find more (one or a few requests). Settings saved before the stages existed are read with
  their old defaults (`מיוחדים דחופים`, a `נקודות איסוף` status, no paid statuses) replaced
  by these; a name an admin chose stays, and a stage with a status of its own keeps taking all
  of it.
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
- Every comment the service writes starts with a short tag made from the job's key
  (`[מחסן #…]`), and is cut to 500 characters, so a long note can never push the tag out of
  what Konimbo keeps. A retried write first reads the order and looks for the tag, so a write
  whose answer was lost is not repeated.
- Writes to one order run in order, one at a time.
- **What a write is checked against** (`services/jobs.py`). The worker reads the order just
  before each write, and:
  - *Already there.* An order that already has the status a job would set (the office set it,
    or an earlier job did) gets no second line: the job ends as `unchanged`, is left out of
    the write history and is not something to undo.
  - *Answered once.* Once Konimbo answered a write, the job never sends it again, even when the
    tag cannot be read back. It ends as done when the order has the status, and as
    `konimbo_unverified` for a person when it does not.
  - *Left the warehouse's hands.* A status job is not sent when the order is no longer in a
    status the warehouse works on (the office cancelled it, or sent it another way): the job
    fails with `order_left_scope` and the package is flagged for review. A person can still
    send it from the office screen, after a confirmation that says so.
  - *Overtaken.* A job is not sent, and cannot be retried, when a newer write of the same
    order already went through (`job_superseded`): an old "preparing" must not land on top of
    "awaiting pickup".

## Packing history

The admin's packing history (`/warehouse/history`) opens the Konimbo write audit. It shows
confirmed writes and recorded send attempts. A separate tab lists saved packages. Both views
read the warehouse database, so opening or refreshing them uses no Konimbo API requests.
While safe mode is active, the write audit opens normal-mode records for review.

Before sending a status update, the worker reads the order from Konimbo and saves the previous
status and a fingerprint of its history. Undo can restore the latest eligible status once an
admin confirms it in normal mode. The worker reads the order again and checks the current
status and history before appending the restoration. Konimbo has no conditional status write,
so an edit made between that read and write can still race with the restoration.

Konimbo's history is append-only. Undo covers status restoration and records its own entry.
Updates without a verified previous state, and updates associated with a shipment or label,
require manual review. Older jobs remain visible with the information available at the time.

Undo puts back the order's status in Konimbo and nothing else: the package keeps its packing
state in the warehouse database, a shipment Konimbo already sent to Cargo is not cancelled,
and a printed label stays printed. A write is offered for undo only when its tag was read back
from the order, so the history the fingerprint describes is known to be the one the write
left.

## The import

Every `sync_interval_seconds` (default 120), when the request budget has room for it, the
worker reads each stage status once, every page and however old the orders (`import_days`, 0
by default, limits it to the orders created in the last days):

- A status with no orders is an empty listing (Konimbo answers it with `404`), never a reason to
  stop: the stages after it are still read.
- A new order becomes a fulfillment in its stage, with its lines and its notes. The storefront's
  quantity selector is omitted from packing lines, since each product row carries its quantity. The
  customer's order note and the comments the office wrote in the order history, each split
  into packing notes (to confirm) and delivery notes (for the courier), are shown as plain text
  with URLs and link metadata removed.
- A known order is updated from Konimbo. Packing progress and confirmations stay here. A line
  that changed while being packed is flagged for the employee.
- If the office moves an order between categories, the queue follows. If it moves it to
  awaiting inventory, the order appears under the awaiting-inventory filter and leaves automatic
  packing navigation until stock arrives.
- Once Konimbo confirms that all of a packing unit's orders have left the stages, it leaves
  the active queue. Progress is kept and an order in progress is flagged for the packer.
  A listing can shift while it is paged, so missing orders are read individually
  (`GET /orders/{id}`, at most 10 per import and least recently seen first). The sync reports
  any orders still pending verification, and later runs continue that work.
- The service's own statuses (packing started, sent to Cargo) hold every order the office ever
  moved there, so they are read only as far back as the oldest order the warehouse is working
  on, and not at all when it works on none.
- A failed payment keeps an order out of the queue.
- Duplicate orders (same customer, same items, close in time) are grouped and wait for a
  person to decide; nothing is merged automatically, and a matching phone alone is never
  enough.

Real orders repeat themselves: the office can write the same comment on two statuses, and an
order can hold the same upgrade twice. A repeated comment is one note, a repeated item or
upgrade is a line of its own (`#2`), and every text is cut to its column's length (PostgreSQL
refuses a longer one). Each order is saved in a savepoint of its own: one that still cannot be
saved is left out and logged (its number, the error's type and where it happened), the others
are imported, and the run is `partial` with `orders_not_imported`, so orders that were not
seen never leave the queue. A failure the import did not expect is recorded as a failed run
(`sync_failed`) instead of an error answer. The settings page shows the run's message; the log
screen shows the details.

## Stock

The stock screen (`GET /api/v1/stock`, any employee) lists the store's products with their
stock, what is sold out, and what the open orders still need. Nothing on it writes to the
store, in any mode, and packing never changes the stock.

- **Reading the catalog.** Every `stock_sync_minutes` (default 10; 0 turns it off) the worker
  of the mode on the screens reads the next pages of `GET /items`, 20 products a page, at most
  10 pages a run, and only while more than 20 requests are left in the budget, so the import
  and the writes always have room. A large catalog is read over a few runs; where the reading
  has come to is kept (`runtime_settings.stock_read`), and the screen shows it. When a whole
  reading ends, a product it did not see has left the catalog. An admin can read the next
  pages at once (`POST /api/v1/stock/refresh`).
- **What Konimbo gives.** `quantity` is the simple stock (Konimbo's documentation: an
  integer). A product with stock variants has them in `inventory` (`code`, `free`), each
  variant's stock; the documentation describes `inventory` for writes, so a store that does
  not return it on a read shows the product's simple stock only. A product with no number is
  shown as stock not kept.
- **What the open orders need.** For each product, the units of the product lines of open
  orders (in the queue, under review, set aside, awaiting stock or being packed) that are not
  in a box yet, how many orders need it, how many of them wait for stock, and the units
  packers reported missing. An upgrade line with a stock code (`inventory_code`) counts for
  that variant. A line without a product ID joins the catalog product with its SKU.
- **What the stock means.** Konimbo lowers a product's stock when a customer places an
  order, and only then, and lets customers order only what is in stock (the store owner's
  account, 2026-12-01; the API documentation does not say). So the stock is what is left to
  sell: every open order is already taken off it, and the screen shows it as Konimbo gives
  it. A product is sold out when its stock, or one of its variants' stock, is at zero or
  below; sold-out products come first, then those whose orders wait for stock or that packers
  could not find.

## Product pictures

The order and stock imports discover picture URLs from Konimbo. The image cache gives priority
to orders being packed, tries alternate catalog images when a download fails, and uses the
deployment's proxy and certificate settings for public HTTPS downloads. Set
`TEVA_PRODUCT_IMAGE_HOSTS` to a JSON list of hostnames if the catalog uses another image host.
The image bytes are stored in the active mode's database and served through the signed-in
warehouse API. Missing images are retried after a day. The image cache log reports how many
products it checked and cached.

## Rate budget

Konimbo allows 100 requests per 10 minutes per token. The client keeps its own sliding window
(`konimbo_request_budget`, default 70), reads Konimbo's rate headers when present, and stops
for the rest of the window on a 429. Konimbo pages by 20, so a few hundred open orders take a
dozen or more requests an import. The import reads a page only while more than 15 requests
are left, so the writes keep their room, and the worker starts an import only when the budget
has room for as many requests as the last one took (the import's card shows them,
`requests`); a listing longer than 50 pages is cut short and the import is `partial`
(`konimbo_listing_too_long`). Konimbo's support can raise the page size for a token, which
divides these requests. Product detail lookups run while at least 10 requests are left, and
the stock catalog while more than 20 are. Downloading an image from a known URL uses no
Konimbo API request. The import status on the screen shows the requests left.

## The three modes

In live mode the warehouse screens serve one of three modes, chosen by an admin on the settings
screen (`PUT /api/v1/store` with `{"store": "mock"}`, `"safe"` or `"konimbo"`). Each runs with
a database, a Konimbo client, services and a worker of its own (`services/stores.py`), so their
orders, jobs and warehouse settings never meet.

| Mode | Reads | Writes to the store | Cargo and labels | Database |
| --- | --- | --- | --- | --- |
| Mock store, `mock` (קונימבו מדומה) | the mock store's invented orders; no API key | to the mock store | never | `TEVA_KONIMBO_MOCK_DATABASE` (`delivery_mock`) |
| Safe mode, `safe` (מצב בטוח) | the real store, read only | never: kept in its own database | never | `TEVA_KONIMBO_SAFE_DATABASE` (`delivery_safe`) |
| Normal mode, `konimbo` (מצב רגיל) | the real store | after the person confirms each one | yes | `TEVA_POSTGRES_DATABASE` |

- **Mock store.** Runs when `TEVA_KONIMBO_MOCK_URL` is set (below).
- **Safe mode.** Runs when `TEVA_KONIMBO_TOKEN` is set. Its client is read only twice over: its
  transport lets out only the four reads (a `GET` with no body to `/orders`, `/orders/{id}`,
  `/items` or `/items/{id}`) and refuses anything else before it leaves the process
  (`konimbo_read_only`), and its status write refuses at once. Each status or note job is
  recorded as *test mode* and finished without a request. A status change is then shown on the
  order in safe mode's database, and kept across imports until Konimbo itself gives the order a
  newer status. Safe mode has no Cargo client and no label printer: a label fetched for a real
  order would be printed for a test. It shares the API key's request budget with normal mode.
- **Normal mode.** An admin chooses it on the settings screen; it needs no server setting
  beyond the API key, and is never chosen by itself while another mode runs. While it is on,
  every warehouse screen warns that the work is on the real store. A request that
  would write to Konimbo or create a Cargo shipment is refused with `409
  store_write_unconfirmed` and the list of what it would change (`effects`), and nothing of it
  is kept. The screen shows the list and, once the person confirms, sends the same request
  again with the header `X-Teva-Confirm-Store: yes`. This covers starting an order (the
  preparing status), finishing it (the transmit status, awaiting pickup), a print that finishes
  an order, the retry of a write and a shipment the service creates in Cargo. A voice command
  that would write answers with the outcome `confirm`, and the screen asks. Work the service
  does by itself does not ask again: the follow-up jobs of a confirmed action, and an order
  left unfinished for 30 minutes with items missing.

- **A trial of normal mode.** Normal mode can be opened for chosen orders only: up to ten
  order numbers, given with the choice (`PUT /api/v1/store` with `store: "konimbo"` and
  `trial_orders`). While the trial lasts every other order is locked. It is shown in the queue
  (`locked`, after the trial's packages, and not counted as ready) but cannot be opened, packed, linked to a shipment or have a label printed
  (`trial_other_order`); "next order" gives only the trial's packages; a package holding two
  orders needs both in the trial; and no job of another order is claimed or sent, the ones
  that were already waiting in normal mode's database included. The limit is checked where
  work begins (`Work`), where a job is written (`completion.store_job`), where a shipment or a
  label is asked for, in the worker, and last in the Konimbo client itself, which refuses a
  status write to any other order before it leaves the process. Reads are not limited: the
  import goes on as usual. An order left open by someone when the trial began is paused
  without a write. `GET /api/v1/info` answers `trial` with each trial order and how far its
  package got. The trial ends when an admin chooses a mode again: normal mode without
  `trial_orders` is normal mode for every order. Its choice answers `waiting_writes`, the
  number of writes that wait in normal mode's database and would then be sent (each is still
  checked against the order first, as above).

**Choosing.** With no choice recorded, the screens serve the safest mode that runs: safe mode,
then the mock store, never normal mode while another one runs. The choice is kept in normal
mode's database, the switch is audited, and every open screen refetches at once; a restart
keeps it. A choice that cannot be honoured falls back to the safest mode, and the fallback is
recorded: its mode is gone, it was made before safe mode existed (when "konimbo" meant Konimbo
without writes), or it was made while safe mode did not run and now it does. A trial is
recorded as a value of its own (`"store": "trial"` with its orders), so a restart keeps the
trial, a record whose orders cannot be read falls back to the safest mode, and a version of
the service from before the trial existed reads it as an unknown mode and falls back too:
none of them can turn a trial into normal mode for every order. A mode whose
database is missing or
unreachable is left out and shown as unavailable (`database_unavailable`); the others start.
Only the mode on the screens imports: safe and normal mode share one API key, whose request
budget must not be spent twice. The mock store's and safe mode's workers keep running their
jobs (neither reaches the real store), but normal mode's jobs wait while another mode is on
the screens: a write a person confirmed just before an admin switched, or one the worker
records by itself (an abandoned order's "awaiting inventory"), goes out only once an admin
chooses normal mode again. So while safe mode or the mock store is on the screens, nothing at
all reaches the real Konimbo or Cargo but safe mode's reads. Each mode keeps its own warehouse settings, so the status
names chosen in safe mode are chosen again in normal mode. `GET /api/v1/info` answers `store`
(the mode served now), `stores` (each mode, whether it can be chosen and the settings it
lacks), each mode's readiness (`konimbo`, `konimbo_safe`, `konimbo_mock`) and
`confirm_store_writes`. Every warehouse screen says which mode it serves.

Without the mock store and safe mode there is nothing to switch. Normal mode alone (a token, no
mock store, safe mode's database missing) was chosen by nobody, so its writes are recorded as
test mode until `TEVA_KONIMBO_WRITES=true`.

## The mock store

`teva_delivery.mock_konimbo` is a small HTTP service that answers the five calls above, and
nothing else but its own reset (below), with invented orders kept in a JSON file. In live mode the service runs it next
to Konimbo (`TEVA_KONIMBO_MOCK_URL`), end to end through the real Konimbo client: the import
with its paging and rate headers, the status writes, their read-back, and the shipment number.
No real order is read or written. Its writes are always on, and it never reaches Cargo or the
label printer: its shipment numbers are invented, and a label fetched for one would be a real
customer's.

- **Orders.** It starts with the demo orders (20001 and up) and adds invented ones from 30001
  (`add`): customers with `example.com` addresses and `05x-00001xx` phones, the demo products,
  packing and delivery notes, and a mix of the stages.
- **Statuses.** A status whose title is one of the store's options (`KONIMBO_MOCK_STATUSES`,
  by default the names the service starts with) changes the order's status; any other title,
  such as the warehouse note, only adds a history line, as in Konimbo.
- **Cargo.** Like the demo store, it plays Konimbo's Cargo integration: the first status in
  `KONIMBO_MOCK_CARGO_STATUSES` (by default `נשלח ל-Cargo` and `ממתין לאיסוף`) on an order
  that ships adds a history line by the user `Cargo` with a shipment number from 51000001.
  The wording of that line is our guess (`docs/open-questions.md`).
- **Limits.** The token must match (`KONIMBO_MOCK_TOKEN`), and 100 requests per ten minutes
  are allowed, with Konimbo's rate headers. A `PUT` takes only `{"order": {"statuses": […]}}`.
  Items have no pictures. The catalog is the demo products with invented stock, a few of
  them short of what the orders need, and a product with stock variants. The mock store never reaches Cargo, so the label step is skipped and
  the order goes straight to awaiting pickup.

**Starting over, from the settings screen.** In mock mode an admin can throw the mock store's
orders away and have new ones made as they ask (`POST /api/v1/store/mock/reset`, admins only,
`domain/mock_orders.py`):

| Option | What it sets | Default |
| --- | --- | --- |
| `demo_orders` | keep the fixed demo orders (20001 and up) | yes |
| `regular`, `self_pickup`, `urgent`, `pickup_points`, `consolidation`, `awaiting_inventory` | how many new orders of each kind (300 at most in all) | 10, 2, 3, 3, 1, 0 |
| `min_items`, `max_items` | products per order (1 to 10) | 1 to 4 |
| `max_quantity` | units of each product, at most (1 to 20) | 3 |
| `packing_notes`, `delivery_notes` | the share of orders with a packing or a delivery note, in percent | 40, 30 |
| `duplicates` | orders placed twice by the same customer a few minutes apart, for the duplicate review | 0 |
| `seed` | the same number makes the same orders again; empty makes new ones each time | empty |

The new orders are numbered from 30001 again. Each kind is placed in the status the mock mode's
settings give its stage, so renamed statuses still land in the right queue; pickup points, home
courier and self pickup are new orders shipped to a `נקודות איסוף BOX`, by `שליח עד הבית` and by
`איסוף עצמי בתיאום מראש בלבד`. Every customer has a phone and an e-mail of their own, so
only the duplicates asked for look like duplicates.

Because the numbers start again, the mock mode's database forgets the old orders with them: their
packing, jobs, shipments, prints, duplicate reviews and transcripts (`services/mock_reset.py`).
Its settings, the statuses it learned, product nicknames, the catalog, the import history and
the audit log stay. The mock mode's worker waits meanwhile. When the screens serve the mock store
the import runs at once, and every screen refetches. The service calls the mock's own
`POST /v1/mock/reset` (`providers/mock_admin.py`), with the token in the body; Konimbo has
nothing like it, and neither Konimbo mode can be reset.

```bash
KONIMBO_MOCK_TOKEN=any-value python -m teva_delivery.mock_konimbo serve --port 8100
python -m teva_delivery.mock_konimbo add 3                 # three new orders, as from the site
python -m teva_delivery.mock_konimbo add --status "משלוחים דחופים/מיוחדים"
python -m teva_delivery.mock_konimbo list                  # every order and its status
python -m teva_delivery.mock_konimbo show 20001            # what the warehouse wrote on it
python -m teva_delivery.mock_konimbo reset --extra 10      # start over (the store only)
```

`reset` on the command line starts the store over but leaves the mock mode's database as it is,
with the packing of the old orders whose numbers come back; prefer the settings screen.

The orders live in `KONIMBO_MOCK_DATA` (by default `$TEVA_DATA_DIR/konimbo-mock.json`); the
commands and the server change it under a lock, side by side. `docs/operations.md` shows how a
deployment runs it.

**One store per database.** Order numbers of the demo store, the mock store and Konimbo can be
the same, and a status waiting for a test order would reach the real order with that number.
So the first import records which store the database belongs to (`demo`, `mock`, `safe` or
`konimbo`), and the service refuses to import from or start against another one. Safe mode's
orders are real, but what was packed in it was a test, so it never shares normal mode's
database either. The three databases must differ (`TEVA_KONIMBO_MOCK_DATABASE`,
`TEVA_KONIMBO_SAFE_DATABASE` and `TEVA_POSTGRES_DATABASE`); with SQLite they are
`delivery-mock.sqlite3` and `delivery-safe.sqlite3` next to `delivery.sqlite3`.
