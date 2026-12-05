# Operations

## Modes

- **demo** (the default): invented orders in an in-memory store, a fake Cargo and a fake
  printer, and a simulation of Konimbo's Cargo integration. Nothing leaves the process.
  SQLite in `TEVA_DATA_DIR` unless PostgreSQL is configured. `TEVA_AUTH_DISABLED=true`
  is allowed here only, for local work and browser tests.
- **live**: the real Konimbo store, Cargo, teva-printer, speech and AI, each only once it is
  configured; whatever is missing is shown on the screen (`GET /api/v1/info`). Requires the
  workspace sign-in and PostgreSQL. Konimbo and Cargo writes stay off until each is enabled.
  Konimbo itself runs in up to three modes an admin switches between (the mock store, safe
  mode and normal mode, below and in `docs/konimbo.md`).

## Settings

Environment settings start with `TEVA_` (`core/config.py` documents each one). Secrets are
never logged and never shown on the screen.

| Group | Settings |
| --- | --- |
| Service | `MODE`, `DATA_DIR`, `TIMEZONE` (Asia/Jerusalem), `LOG_FORMAT` (`json` in deployments), `LOG_LEVEL` |
| Database | `POSTGRES_HOST`, `_PORT`, `_DATABASE`, `_USER`, `_PASSWORD`, `_SSLMODE` |
| Sign-in | `AUTH_URL` (the workspace auth service), `AUTH_SERVICE_KEY` (= `TEVA_AUTH_DELIVERY_KEY` there), `AUTH_COOKIE_NAME` |
| Konimbo | `KONIMBO_TOKEN`, `KONIMBO_SAFE_DATABASE` (safe mode's database), `KONIMBO_MOCK_URL`, `KONIMBO_MOCK_TOKEN` and `KONIMBO_MOCK_DATABASE` (the mock store), `KONIMBO_WRITES` (normal mode's writes when it runs alone), `KONIMBO_STATUS_*`, `KONIMBO_MATCH_*` (the shipping texts of the stages that share a status), `TRANSMIT_ON`, `KONIMBO_NOTE_TITLE`, `KONIMBO_STATUS_USERNAME`, `KONIMBO_PAID_STATUSES`, `KONIMBO_PAID_CATEGORIES`, `KONIMBO_FAILED_PAYMENT_STATUSES`, `IMPORT_DAYS` (0, the default, reads every age), `SYNC_INTERVAL_SECONDS`, `KONIMBO_REQUEST_BUDGET`, `PRODUCT_IMAGES`, `STOCK_SYNC_MINUTES` |
| Cargo | `CARGO_TOKEN` (all labels need), `SHIPMENT_SOURCE`, `SHIPMENT_NUMBER_PATTERN`, `SHIPPING_RULES` (JSON), `CARGO_STATUS_SYNC_MINUTES`; only for the `cargo` source: `CARGO_WRITES`, `CARGO_CUSTOMER_CODE_EXPRESS`, `_BOX`, `CARGO_FROM_*` (a customer code also lets the service check numbers with Cargo and follow delivery) |
| Labels | `PRINTER_URL`, `PRINTER_TOKEN` (standalone teva-printer only), `LABEL_PRINTER_ID`, `PRINT_DIRECT`, `AUTO_PRINT`, `REQUIRE_LABEL_PRINT` |
| Voice | `STT_URL`, `STT_TOKEN`, `STT_MIN_CONFIDENCE`, `VOICE_HANDS_FREE_CONFIDENCE`, `VOICE_DUPLICATE_SECONDS`, `VOICE_TRANSCRIPT_DAYS`, `AI_PROVIDER`, `ANTHROPIC_API_KEY`, `AI_MODEL` |
| Packing | `LEASE_SECONDS`, `WORKER_ENABLED`, `WORKER_POLL_SECONDS`, `JOB_MAX_ATTEMPTS` |

**The settings screen.** Status names, the transmit status and moment, payment statuses, the
shipment source and number pattern, shipping rules, the label printer and the print rules are
also stored in the database and changed at runtime by an admin (`PATCH /api/v1/settings`). The
environment gives their first values; a change on the screen wins and is audited. The screen
offers the Konimbo status names seen so far and the printers teva-printer knows.

## Deployment

`.github/workflows/checks.yml` runs on pull requests and pushes to `main`, `master`, `dev` and
`develop`: lint, types, tests (SQLite and PostgreSQL), the Docker image in demo and in live
mode, and the speech image. A push to `main` deploys to the **production** GitHub environment
in live mode; a push to `dev` deploys to **staging** in demo mode. *Run workflow* with
*Deploy* does the same for the chosen branch. The first push that creates a branch does not
deploy.

The jobs run on the workspace's own runners (Zoomies, label `zoomies-ubuntu`), as teva-frontend's
do. The repository is public, so a pull request from a fork runs on GitHub's runners instead:
code from outside never runs on the local machines. Zoomies starts a fresh runner with its own
Docker for each job and sets `DOCKER_HOST` to it; the deploy job clears it before it talks to
the server over SSH.

The deploy job reaches the Docker server over SSH through Cloudflare Access, like teva-printer,
writes the `RUNTIME_ENV` secret to `deploy/runtime.env` and runs Compose:

- `deploy/compose.yml`: the service, as `teva-delivery:8000` on the workspace network
  (`teva-<environment>`), data in the `delivery-data` volume.
- `deploy/compose.database.yml`, added when `TEVA_POSTGRES_HOST` is set: joins the
  database network (`TEVA_DB_NETWORK`, default `teva-db`).
- `deploy/compose.stt.yml`, added when `TEVA_STT_URL` is set: the speech service as
  `teva-delivery-stt:9000`. The first start downloads the model (about 1.6 GB) into the
  `stt-models` volume; until then voice falls back to the browser. Only
  `TEVA_STT_TOKEN` is passed to it, as `STT_TOKEN`.
- `deploy/compose.konimbo-mock.yml`, added when `TEVA_KONIMBO_MOCK_URL` is
  `http://teva-konimbo-mock:8000/v1`: the mock Konimbo store, on a network only the service
  shares. Only `TEVA_KONIMBO_MOCK_TOKEN` is passed to it, as `KONIMBO_MOCK_TOKEN`.
  `TEVA_KONIMBO_URL` (the earlier way, the mock store in Konimbo's place) stops the deploy
  before it touches the running service; `deploy/setup-mock-konimbo.sh` converts it.

Compose runs with `--remove-orphans`, so a service whose file is no longer loaded stops.
Before it, in live mode, `deploy/ensure-safe-database.sh` creates safe mode's database
(`TEVA_KONIMBO_SAFE_DATABASE`, default `delivery_safe`) in the PostgreSQL container when
`RUNTIME_ENV` has a Konimbo token and the database is missing, owned by `TEVA_POSTGRES_USER`.
It never fails the deploy: without the database the service starts with safe mode shown as
unavailable.

GitHub environment secrets: `RUNTIME_ENV`, `DEPLOY_SSH_KEY`, `DEPLOY_KNOWN_HOSTS`,
`CF_ACCESS_CLIENT_ID`, `CF_ACCESS_CLIENT_SECRET`, and optionally `DEPLOY_USER` and
`DEPLOY_PORT`. Variables: `TEVA_DB_NETWORK` if the database network is not `teva-db`,
`TEVA_POSTGRES_CONTAINER` if the PostgreSQL container is not `teva-postgres-postgres-1`.
`deploy/runtime.env.example` lists the lines `RUNTIME_ENV` holds.

The service applies its migrations on start (Alembic, under an advisory lock on PostgreSQL).
`/healthz` checks the database and is the container's health check; `/livez` only says the
process answers.

## Going live, step by step

Each step can be checked on the screen before the next one.

1. **Database.** On the PostgreSQL server (`teva-postgres-postgres-1` on `teva-db`), create
   a `delivery` user and database. Put `TEVA_POSTGRES_*` in `RUNTIME_ENV`.
2. **Sign-in.** Generate a key of at least 32 characters. Set it as `TEVA_AUTH_DELIVERY_KEY`
   in teva-media-master's runtime settings and as `TEVA_AUTH_SERVICE_KEY` here, with
   `TEVA_AUTH_URL=http://teva-auth:8002`.
3. **Frontend.** Deploy teva-frontend with the warehouse module; its nginx sends
   `/services/delivery/` to `teva-delivery:8000`, WebSocket included.
4. **Deploy in live mode** with only the above. The screen opens with an empty queue and says
   Konimbo, Cargo and the printer are not connected.
5. **Konimbo, safe mode.** Add `TEVA_KONIMBO_TOKEN` (`deploy/setup-konimbo-modes.sh` does it,
   below). The screens start in safe mode. On the
   settings screen press *Learn the store's statuses* and check the stages against the
   office's lists in Konimbo's admin (`docs/konimbo.md`: status, shipping text, paid only),
   awaiting pickup, the warehouse note title (one that is not a store
   status) and the transmit status. Check that the queue shows the right orders. Packing works;
   every Konimbo write is recorded as *test mode* in safe mode's database and never sent.
6. **Cargo labels.** Add `TEVA_CARGO_TOKEN` (`deploy/setup-cargo.sh` does it, and checks the
   key against the label of a real shipment). The token alone prints labels; the customer
   codes and the sender's address are only for the `cargo` source. Set
   `TEVA_PRINTER_URL=http://teva-printer:8000` and choose the label printer on the settings
   screen. Link a real shipment by hand on a test order and print its label.
7. **Normal mode, one order first.** Only after the mock store and safe mode worked. On the
   settings screen choose *a trial of normal mode* and give the number of one real order (up
   to ten): every other order is locked, on the screens and in the service, until an admin
   chooses a mode again. Choose the status names again (each mode keeps its own settings).
   Pack that order end to end, confirming each write the screen asks about, and check in
   Konimbo's admin that its history has the transmit status, the Cargo shipment and awaiting
   pickup, each line starting with `[מחסן #…]`, and that no other order changed. The packing
   history (`/warehouse/history`) lists the same writes. Then choose normal mode for every
   order; the screen says how many earlier writes are waiting to be sent, if any. Only with
   the `cargo` shipment source: `TEVA_CARGO_WRITES=true`.
   **Konimbo creates the shipments** (the warehouse's flow since 2026-12-05): `bash
   deploy/setup-cargo.sh` on the Docker server asks for Cargo's API key (not shown), checks it
   against a real shipment's label, stores `RUNTIME_ENV` and deploys, then says what to choose
   on the settings screen. It asks for the customer codes and the sender's address, and turns
   on `TEVA_CARGO_WRITES`, only if the service should create the shipments itself
   ([cargo-and-labels.md](cargo-and-labels.md), "Setting it up").
8. **Voice.** Set `TEVA_STT_URL=http://teva-delivery-stt:9000` and a `TEVA_STT_TOKEN`;
   optionally `TEVA_AI_PROVIDER=anthropic` with `TEVA_ANTHROPIC_API_KEY`.

## The three Konimbo modes

The warehouse screens serve one of three modes, which an admin chooses on the warehouse
settings screen; every screen says which one it serves. `docs/konimbo.md` ("The three modes")
says what each does.

| Mode | On the screen | Needs | Writes to the real store |
| --- | --- | --- | --- |
| Mock store | קונימבו מדומה | `TEVA_KONIMBO_MOCK_URL` (below) | never |
| Safe mode | מצב בטוח | `TEVA_KONIMBO_TOKEN` and `delivery_safe` | never |
| Normal mode | מצב רגיל | `TEVA_KONIMBO_TOKEN` | after the person confirms each write |

With no choice recorded, the screens start in the safest mode that runs, never in normal mode
while another one runs.

**The quick way.** On the Docker server, `bash deploy/setup-konimbo-modes.sh` (or download it
from the repository). It reads the running service's settings, asks for the Konimbo API key
when the service has none (typed, not shown, never left in a file), creates `delivery_safe`
through the PostgreSQL container, stores the new `RUNTIME_ENV` and starts the deploy when the
GitHub CLI is signed in, or prints what to paste, and waits for safe mode's first import.
Options: `--new-key` replaces the key, `--check` only does the waiting, and `--audit` (read only)
shows what each mode's database and the service's log say about writes: the changes safe mode
kept instead of sending, every write normal mode ever sent or has waiting, and any request safe
mode's read-only client refused. Running it twice is safe.

By hand:

1. **Safe mode's database.** The deploy creates it. To do it yourself: `docker exec -u
   postgres teva-postgres-postgres-1 psql -c 'CREATE DATABASE delivery_safe OWNER delivery'`.
2. **RUNTIME_ENV.** Add `TEVA_KONIMBO_TOKEN=<the API key>`; `TEVA_KONIMBO_SAFE_DATABASE`
   defaults to `delivery_safe`. Deploy. The settings screen lists the three modes, and the
   screens serve safe mode.
3. **Normal mode.** An admin chooses it on the settings screen; no server setting is needed.
   Every warehouse screen warns while it is on, and each write to the store asks first.
4. **Removing the key.** Remove `TEVA_KONIMBO_TOKEN` and deploy: safe and normal mode stop,
   and the screens serve the mock store. Safe mode's orders stay in `delivery_safe`.

## Testing with the mock Konimbo store

Live mode can run the mock store (`docs/konimbo.md`) next to Konimbo, to try the whole flow,
writes included, before or beside the real store. Its orders, jobs and warehouse settings live
in a database of their own, and it never reaches Cargo or the label printer.

**The quick way.** On the Docker server, `bash deploy/setup-mock-konimbo.sh` (or download it
from the repository) does all of the steps below: it creates `delivery_mock` through the
PostgreSQL container, adds the mock store's settings to the running service's own, stores the
new `RUNTIME_ENV` and starts the deploy when the GitHub CLI is signed in, or prints what to
paste, and waits for the first import. `--check` only does the waiting. Running it twice is
safe. It also converts the settings of its earlier version (`TEVA_KONIMBO_URL`, the mock store
in Konimbo's place), taking Konimbo's back from `~/tava-delivery-mock/runtime.env.konimbo`.

By hand:

1. **A database of its own.** On the PostgreSQL server create `delivery_mock`, owned by the
   `delivery` user. The container lets its `postgres` OS user in without a password (as root,
   peer authentication fails): `docker exec -u postgres teva-postgres-postgres-1 psql -c
   'CREATE DATABASE delivery_mock OWNER delivery'`. The service refuses a database that
   already holds another store's orders.
2. **RUNTIME_ENV.** Next to Konimbo's own lines, which stay as they are:

   ```
   TEVA_KONIMBO_MOCK_URL=http://teva-konimbo-mock:8000/v1
   TEVA_KONIMBO_MOCK_TOKEN=any-long-random-value
   TEVA_KONIMBO_MOCK_DATABASE=delivery_mock
   ```

   Deploy. The settings screen lists Konimbo and the mock store apart, with a switch for
   admins; the mock store's queue fills with the test orders within a minute.
3. **Switching.** On the settings screen an admin chooses the mock store, safe mode, a trial
   of normal mode (chosen orders only) or normal mode. Every warehouse screen says which one
   it serves, and shows a notice while it is not normal mode for every order.
4. **Starting over.** In mock mode, the settings screen has "התחלה מחדש של החנות המדומה" for
   admins: how many orders of each category, products and units per order, notes, duplicates
   and a seed (`docs/konimbo.md`). It throws the mock store's orders away, makes the new ones,
   forgets the old packing in `delivery_mock` and imports at once.
5. **New orders.** On the Docker server, in the `teva-delivery-production-konimbo-mock-1`
   container: `python -m teva_delivery.mock_konimbo add 5` (or `list`, `show ID`).
   The next import picks them up (`POST /api/v1/sync/run` runs one at once, for the store the
   screens serve).
6. **Removing it.** Remove the three `TEVA_KONIMBO_MOCK_*` lines and deploy. The mock store
   stops and the screens serve safe mode (or normal mode, when it is the only one); its orders
   stay in `delivery_mock` and its volume.

## Day to day

- **Jobs.** A Konimbo write or a shipment lookup that failed is shown on its order; an admin
  can retry it (`POST /api/v1/jobs/{id}/retry`) after checking the order in Konimbo. A write
  that stopped because the office moved the order elsewhere (`order_left_scope`) is sent only
  after a confirmation that says so, and one overtaken by a newer write (`job_superseded`)
  cannot be retried.
- **Uncertain things.** An uncertain Cargo shipment or label print is never repeated by itself.
  Check Cargo or the printer, then link the shipment, confirm it was not created, or reprint.
- **Import.** `GET /api/v1/sync` shows the last runs and the Konimbo requests left;
  `POST /api/v1/sync/run` runs one now (admin).
- **Retention.** Voice transcripts are deleted after `voice_transcript_days`; stored action
  answers after two days. Orders, events and the audit log are kept.
- **Logs** are JSON lines with a request ID, never customer details or secrets.

## The log screen

Admins read the service's recent log on the warehouse's log screen ("יומן מערכת", from the
settings page), served by `GET /api/v1/logs` (admin only): newest first, by level
(`INFO`, `WARNING`, `ERROR`), by request ID, by a word, and older pages with `before`.

- **What an entry holds.** The time, level, logger, message, the request ID, the mode whose
  work wrote it (`konimbo`, `safe`, `mock` or `demo`), the structured fields (order and job
  IDs, codes, counts, the HTTP status Konimbo answered) and, for an error, its type and where it
  happened: each frame's file, line, function and line of code. A database error adds what names
  only the schema: the driver's error, the SQLSTATE, the table, column and constraint.
- **What it never holds.** An exception's text. A database error's text has the statement's
  parameters, that is, the customer's name, address and notes; a provider's error has its
  answer. The same rule applies to the container's log (`docker logs`), so an entry can be
  copied from the screen and sent on as it is.
- **Where it is kept.** The last 5,000 entries in memory, and every entry in
  `<data_dir>/logs/teva-delivery.jsonl` (the `delivery-data` volume), rotated at 2 MB with four
  older files, so the screen shows what happened before a restart (`TEVA_LOG_DIR` moves the
  folder). If the folder cannot be written, the screen says so and keeps memory only.
- **Following a failure.** An error answer carries `X-Request-ID`, and every entry of that
  request has it: the screen shows them together. The import logs each run's outcome and
  counts, each order it could not save, and each error answer from Konimbo (status and
  endpoint, never the URL: the API key is in it).
