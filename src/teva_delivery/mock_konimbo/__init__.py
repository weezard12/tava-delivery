"""A mock Konimbo store, for testing the warehouse end to end without the real store.

It answers the Konimbo API v1 calls the service makes (``docs/konimbo.md``) with invented
orders kept in a JSON file, so the real Konimbo client, the import, the status writes and
their read-back run exactly as they will against the store. Like the demo store, it plays
Konimbo's Cargo integration: a status that sends an order to Cargo adds a history comment
with a made-up shipment number.

Run it with ``python -m teva_delivery.mock_konimbo serve`` and point the service at it with
``TEVA_KONIMBO_URL``. ``deploy/compose.konimbo-mock.yml`` runs it next to the service. The
service itself never imports this package.
"""
