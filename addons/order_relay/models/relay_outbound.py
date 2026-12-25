from odoo import api, fields, models
from odoo.tools import SQL

from ..services import snapshot as snap
from ..services.woo_client import OrderNotFound, StoreRejected
from .relay_issue import SOURCE_ISSUES


class RelayOutbound(models.Model):
    """Durable intent to complete one store order (transactional outbox).

    Written in the same transaction as the warehouse validation, so it exists if and only if the goods
    were really delivered. UNIQUE(order_id) makes a second intent for the same order impossible.
    """

    _name = "relay.outbound"
    _inherit = ["relay.job.mixin"]
    _description = "Store update"
    _order = "id desc"

    order_id = fields.Many2one("relay.order", required=True, readonly=True, ondelete="restrict")
    store_id = fields.Many2one(related="order_id.store_id", store=True)
    company_id = fields.Many2one(related="order_id.company_id", store=True)
    message = fields.Char(readonly=True)
    verified_at = fields.Datetime(readonly=True)

    _identity = models.Constraint("UNIQUE(order_id)", "This order already has a store update.")
    _due_idx = models.Index("(next_attempt_at, id) WHERE state = 'pending'")

    _job_cron = "order_relay.cron_outbound"

    @api.model
    def _enqueue(self, order):
        """Create the intent, or reopen one that was stopped before the store was updated."""
        self.flush_model()
        self.env.cr.execute(SQL(
            """
            INSERT INTO relay_outbound AS o (order_id, store_id, company_id, state, attempts, next_attempt_at,
                                             create_uid, write_uid, create_date, write_date)
            VALUES (%(order)s, %(store)s, %(company)s, 'pending', 0, %(now)s, %(uid)s, %(uid)s, %(now)s, %(now)s)
            ON CONFLICT (order_id) DO UPDATE
               SET state = 'pending', attempts = 0, next_attempt_at = excluded.next_attempt_at, last_error = NULL
             WHERE o.state = 'failed'
            """,
            order=order.id, store=order.store_id.id, company=order.company_id.id,
            now=fields.Datetime.now(), uid=self.env.uid,
        ))
        self.invalidate_model()
        self._wake()

    @property
    def _reference(self):
        return f"{self.order_id._client_reference()}/{self.id}"

    def _perform(self, attempt):
        """Read the store, decide, write at most once, read again.

        After an ambiguous attempt (timeout, 5xx) the first read shows whether the write landed, so it is
        confirmed instead of repeated. WooCommerce offers no conditional update: a change made by a person
        between the read and the write below cannot be excluded, only detected by the second read.
        """
        order = self.order_id._lock()
        if order.state != "delivered":
            return self._stop("The order is no longer fully delivered in Odoo", raise_issue=False)
        delivered, _open = order._delivery()
        with order.store_id._client() as client:
            try:
                source = snap.parse_order(client.get_order(order.external_id))
            except (OrderNotFound, snap.InvalidOrder) as error:
                return self._stop(str(error))
            sale = order.sale_order_id
            if source.fingerprint == order.fingerprint and not order._sale_matches(sale):
                return self._stop(f"{sale.name} was edited and no longer matches the store order, so the store was left untouched")
            if source.fingerprint == order.fingerprint and source.status == "completed":
                ours = source.relay_ref == self._reference
                return self._confirm(source, "Confirmed an earlier update whose answer was lost" if ours
                                     else "The store order was already completed")
            if source.fingerprint != order.fingerprint:
                return self._stop("The store order changed after delivery, so it was left untouched")
            if delivered != order._source_by_product():
                count, wanted = sum(delivered.values()), sum(order.line_ids.mapped("quantity"))
                return self._stop(
                    f"{sale.name} now shows {count:g} of {wanted:g} units as delivered, so the store was left untouched")
            if source.status != "processing":
                return self._stop(f"The store order is {source.status}, so it was not completed")
            try:
                client.complete_order(order.external_id, snap.RELAY_META_KEY, self._reference)
            except StoreRejected as error:
                return self._stop(str(error))
            check = snap.parse_order(client.get_order(order.external_id))
        if check.status != "completed" or check.fingerprint != order.fingerprint:
            return self._stop(f"After the update the store shows {check.status} or different content")
        return self._confirm(check, "Completed in the store and read back")

    def _confirm(self, source, message):
        order = self.order_id
        self.write({
            "state": "done", "message": message, "last_error": False, "verified_at": fields.Datetime.now()})
        order._observe(source)
        order._report(SOURCE_ISSUES | {"outbound_failed"})
        order.state = "completed"
        order._log(message, "success")

    def _stop(self, message, raise_issue=True):
        self.write({"state": "failed", "message": message, "last_error": message})
        if raise_issue:
            self.order_id._raise_issue("outbound_failed", message)

    def _exhausted(self, message, unexpected):
        self.order_id._lock()._raise_issue(
            "outbound_failed", f"Gave up after {self.attempts} attempts: {message}")
