import hashlib
from datetime import timedelta

from odoo import api, fields, models
from odoo.tools import SQL

EVENT_RETENTION = timedelta(days=90)


class RelayEvent(models.Model):
    """One received notification. A signal that something changed, never a source of order data."""

    _name = "relay.event"
    _inherit = ["relay.job.mixin"]
    _description = "Store notification"
    _order = "id desc"

    store_id = fields.Many2one("relay.store", required=True, index=True, readonly=True, ondelete="restrict")
    company_id = fields.Many2one(related="store_id.company_id", store=True, index=True)
    external_id = fields.Char(required=True, readonly=True, string="Store order ID")
    order_id = fields.Many2one("relay.order", readonly=True, index="btree_not_null", ondelete="restrict")
    topic = fields.Char(required=True, readonly=True)
    delivery_id = fields.Char(required=True, readonly=True)
    body_hash = fields.Char(required=True, readonly=True)
    claimed_status = fields.Char(readonly=True, help="Status in the notification; shown for diagnosis, never applied.")
    received_at = fields.Datetime(required=True, readonly=True, default=fields.Datetime.now)
    processed_at = fields.Datetime(readonly=True)
    outcome = fields.Selection([
        ("imported", "Imported"), ("no_change", "No change"), ("duplicate", "Exact repeat"),
        ("review", "Sent to review"), ("waiting", "Not ready in the store"), ("closed", "Closed"),
    ], readonly=True)
    message = fields.Char(readonly=True)
    duplicate_of_id = fields.Many2one("relay.event", readonly=True, index="btree_not_null", ondelete="cascade")

    # The delivery ID header is not signed, so the body hash is part of the key: a forged ID can never
    # hide a different message.
    _delivery_unique = models.UniqueIndex(
        "(store_id, delivery_id, body_hash) WHERE duplicate_of_id IS NULL", "This delivery was already recorded.")
    _due_idx = models.Index("(next_attempt_at, id) WHERE state = 'pending'")
    _order_idx = models.Index("(store_id, external_id)")

    # Everything waiting for one order is settled by a single read of the store.
    _job_group_by = ("store_id", "external_id")
    _job_cron = "order_relay.cron_events"

    @api.model
    def _receive(self, store, *, topic, delivery_id, body, external_id, claimed_status):
        """Persist an authenticated notification and return it. Exact repeats are kept as evidence."""
        body_hash = hashlib.sha256(body).hexdigest()
        now = fields.Datetime.now()
        self.env.cr.execute(SQL(
            """
            INSERT INTO relay_event (store_id, company_id, external_id, topic, delivery_id, body_hash,
                                     claimed_status, received_at, state, attempts, next_attempt_at,
                                     create_uid, write_uid, create_date, write_date)
            VALUES (%(store)s, %(company)s, %(external)s, %(topic)s, %(delivery)s, %(hash)s,
                    %(status)s, %(now)s, 'pending', 0, %(now)s, %(uid)s, %(uid)s, %(now)s, %(now)s)
            ON CONFLICT (store_id, delivery_id, body_hash) WHERE duplicate_of_id IS NULL DO NOTHING
            RETURNING id
            """,
            store=store.id, company=store.company_id.id, external=external_id, topic=topic,
            delivery=delivery_id, hash=body_hash, status=claimed_status, now=now, uid=self.env.uid,
        ))
        if row := self.env.cr.fetchone():
            self._wake()
            return self.browse(row[0])
        original = self.search([
            ("store_id", "=", store.id), ("delivery_id", "=", delivery_id),
            ("body_hash", "=", body_hash), ("duplicate_of_id", "=", False)])
        return self.create({
            "store_id": store.id, "external_id": external_id, "order_id": original.order_id.id, "topic": topic,
            "delivery_id": delivery_id, "body_hash": body_hash, "claimed_status": claimed_status,
            "state": "done", "outcome": "duplicate", "processed_at": now, "duplicate_of_id": original.id,
            "message": "Same delivery ID and content as an earlier notification",
        })

    def _perform(self, attempt):
        first, rest = self[0], self[1:]
        outcome, message = self.env["relay.order"]._synchronize(first.store_id, first.external_id, "webhook")
        if attempt > 1:
            message = f"{message} (after yielding to a concurrent worker)"
        order = self.env["relay.order"].search([
            ("store_id", "=", first.store_id.id), ("external_id", "=", first.external_id)])
        done = {"state": "done", "last_error": False, "processed_at": fields.Datetime.now(), "order_id": order.id}
        first.write({**done, "outcome": outcome, "message": message})
        rest.write({
            **done, "outcome": "no_change" if outcome == "imported" else outcome,
            "message": "Covered by the same store read as an earlier notification"})
        # Exact repeats that arrived before the order was known.
        self.search([("duplicate_of_id", "in", self.ids), ("order_id", "=", False)]).order_id = order

    def _exhausted(self, message, unexpected):
        order = self.env["relay.order"]._lock_or_create(self[0].store_id, self[0].external_id)
        self.write({"order_id": order.id, "outcome": "review", "processed_at": fields.Datetime.now()})
        order._raise_issue(
            "internal_error" if unexpected else "store_unreachable",
            f"Gave up after {max(self.mapped('attempts'))} attempts: {message}")

    @api.model
    def _settle_failed(self, order):
        """The store could be read again, so notifications that had given up on it need no attention any more."""
        self.search([("order_id", "=", order.id), ("state", "=", "failed")]).write({
            "state": "done", "message": "Gave up at first; settled by a later read of the store"})

    @api.autovacuum
    def _gc_events(self):
        """Processed notifications are operational noise after a while; orders and history stay."""
        old = self.search([
            ("state", "=", "done"), ("processed_at", "<", fields.Datetime.now() - EVENT_RETENTION)], limit=10000)
        old.unlink()
