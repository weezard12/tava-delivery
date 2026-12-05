# Architecture

```
teva-frontend (warehouse module) ──/services/delivery/──▶ teva-delivery (FastAPI, one process)
                                                            │  ├─ API + WebSocket events
                                                            │  └─ worker thread: outbox jobs, import, status sync
                                                            ├─▶ PostgreSQL (state, outbox, audit)
                                                            ├─▶ Konimbo API v1 (orders, statuses, products and stock)
                                                            ├─▶ Cargo API v2 (label links; shipments in the cargo source)
                                                            ├─▶ teva-printer (Cargo labels, the employee's session passed on)
                                                            ├─▶ stt (local faster-whisper, Hebrew)
                                                            └─▶ Claude (optional, product names only)
```

## Layers

`src/teva_delivery/` follows teva-printer's layout:

- `core/`: settings (`TEVA_*`), logging, the log book (the log screen's records), the clock.
- `domain/`: pure rules with no I/O. The Hebrew parser (`hebrew/`), note classification,
  address splitting, duplicate grouping, packing rules and state transitions, error codes and
  their Hebrew messages, and the provider ports.
- `persistence/`: SQLAlchemy models and Alembic migrations (applied on start under an advisory
  lock on PostgreSQL).
- `providers/`: Konimbo, Cargo, teva-printer, workspace sign-in, speech, Claude, and the demo
  versions. A provider that is not configured is `None`, and the service says so on the screen.
- `services/`: the use cases. `work` (queue, claiming, navigation), `packing` (actions),
  `voice`, `completion` (what happens after packing), `shipments`, `printing`, `jobs` (Konimbo
  writes and finding the shipment number), `sync` (the import), `stock` (the stock screen:
  the catalog read a few pages at a time, what is sold out, and what the open orders need),
  `duplicates`, `aliases`, `overview` (readiness, settings), `worker` (the outbox runner),
  `stores` and `confirmation`.
  In live mode up to three stores run side by side, the modes an admin chooses between: the
  mock Konimbo store (`TEVA_KONIMBO_MOCK_URL`), safe mode (the real Konimbo through a
  read-only client) and normal mode. Each has its own database, providers, services and
  worker, and the screens serve the one an admin chose. In normal mode a request that would
  write to the store is rolled back until the person confirms it (`confirmation`;
  `docs/konimbo.md`, "The three modes").
- `api/`: FastAPI routers, the request-ID middleware and the error handlers.

## A packing unit

The service packs a *fulfillment*: one Konimbo order, or several a person chose to consolidate.

```
READY ─claim─▶ PACKING ─complete─▶ PACKED ─store confirms pickup status─▶ COMPLETED
  ▲               │  │                └─reopen (before the pickup status is sent)─▶ PACKING
  └─pause/skip────┘  └─missing stock + leave─▶ AWAITING_INVENTORY ─stock arrived─▶ READY
REVIEW (duplicate or unverified payment) ─person decides─▶ READY or CANCELLED
```

"Next" never leaves an order half packed: while the packer holds an order, it is refused until
every product and packing note is marked and the order is completed, so nothing is left out of
a box and no packed order misses its awaiting pickup status (`order_not_finished`, which says
what is left, and `order_not_completed`). Pausing, skipping with a reason or reporting
something missing still leaves it. "Previous" may also leave an order nothing was marked in yet.

Progress is an event log (`packing_events`), so undo is "reverse the last confirmation" and
the history of every order is kept.

## Never twice, never the wrong order

- **One packer per order.** Claiming takes a row lock and a lease (`lease_seconds`, renewed by
  the screen's heartbeat). Picking the next order ranks candidates without locking and then
  locks one at a time with `SKIP LOCKED`, so packers asking at the same moment get different
  orders (tested on PostgreSQL).
- **Idempotent actions.** Each button press and voice command carries a key; the same key
  returns the stored answer, a different body with the same key is refused.
- **Outbox jobs.** A Konimbo status, a warehouse note or a Cargo shipment request is a row in
  `jobs`, written in the same transaction as its cause and run by the worker. Writes to one
  Konimbo order run in order.
- **Read back before writing again.** A Konimbo write is marked as sent before it is sent;
  if the answer is lost, the next attempt reads the order and looks for the job's marker
  (`[מחסן #…]`, the first thing in the comment) before writing. A write Konimbo answered is
  never sent a second time, whatever the read shows. A Cargo create that got no answer becomes
  *uncertain* and is never retried by itself: a person checks Cargo and links the number or
  confirms it was not created.
- **Look before every write.** The worker reads the order just before a status write: an
  order already in that status gets no second line (`unchanged`), an order that left the
  statuses the warehouse works on is not written to (`order_left_scope`, for a person), and a
  job overtaken by a newer write of the same order is dropped (`job_superseded`).
  [konimbo.md](konimbo.md) has the rules.
- **Labels.** Asked from Cargo with the API key alone (no customer code). The label link must
  be Cargo's (`https://api-v2.cargo.co.il/labels/…`, or `/storage/shipmentLabels/…` as Cargo's
  documentation shows) and name the shipment linked to this order (`shipment_<number>_…pdf`),
  or nothing is printed. A shipment number belongs to one order only. A print that may have happened is never repeated
  without an explicit reprint.
- **Confirmed writes to the real store.** In normal mode, a request that would add a Konimbo
  write or a Cargo shipment registers a check that runs before its transaction commits; unless
  the request carries `X-Teva-Confirm-Store: yes`, the check rolls the whole transaction back
  and answers `409 store_write_unconfirmed` with what would change. The screen asks the person
  and sends the same request again. The gate is on the server, so no screen can skip it. In
  safe mode the client cannot write at all: its transport refuses everything but reads.
- **A trial of normal mode.** Normal mode can be opened for up to ten chosen orders
  (`services/trial.py`). Every other order is locked at five places, each enough by itself:
  claiming and "next order", writing a job, shipments and labels, the worker, and the Konimbo
  client, which refuses a write to an order outside the trial before it leaves the process.

## Live updates

Services publish `{"type": "fulfillment", "id", "version"}` and `{"type": "queue"}` after
their transaction commits. `/api/v1/events` (WebSocket) forwards them; the screen refetches.
Each event names its store (`"store"`), and a screen hears only the store it serves; a switch
of store sends `{"type": "store", "active"}`, and the screen refetches everything.

## Privacy

Logs carry request IDs, job and order IDs, codes and counts: never customer names, phones,
addresses, tokens, cookies or label links (httpx's own request log is silenced because
Konimbo's token travels in the URL). An exception is logged as its type and frames, never its
text, which can hold SQL parameters or a provider's answer (`core/logging.py`); the log screen
shows the same records to admins (`core/logbook.py`, `GET /api/v1/logs`). Phones and e-mails are masked in the duplicate review.
The AI sees product names, quantities and masked packing notes, never contact details.
