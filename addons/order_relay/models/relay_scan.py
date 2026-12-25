import time
from datetime import timedelta

from odoo import Command, api, fields, models

from ..services import snapshot as snap
from ..services.transactions import in_new_transaction
from ..services.woo_client import StoreError

SCHEDULED_GRACE = timedelta(minutes=2)  # leave very recent orders to their own notification
MAX_WINDOW = timedelta(days=31)
PAGE_BUDGET_SECONDS = 20  # a slow store must not keep one run beyond Odoo's time limit or the lease


class RelayScan(models.Model):
    """One comparison of store orders with Odoo over a fixed window of modification time.

    Pages are addressed by position in the data (last modification time seen, plus the IDs already seen at
    that second), not by page number. An order edited during the scan leaves the window, and with page
    numbers that would shift unseen orders onto pages already read.
    """

    _name = "relay.scan"
    _inherit = ["relay.job.mixin"]
    _description = "Store check"
    _order = "id desc"

    store_id = fields.Many2one("relay.store", required=True, index=True, readonly=True, ondelete="restrict")
    company_id = fields.Many2one(related="store_id.company_id", store=True, index=True)
    kind = fields.Selection([("manual", "Manual"), ("scheduled", "Scheduled")], required=True, readonly=True)
    requested_by = fields.Many2one("res.users", required=True, readonly=True, ondelete="restrict")
    window_start = fields.Datetime(required=True, readonly=True)
    window_end = fields.Datetime(required=True, readonly=True)
    cursor_at = fields.Datetime(readonly=True, help="Modification time of the last order handled.")
    cursor_ids = fields.Json(readonly=True)
    pages = fields.Integer(default=0, readonly=True)
    seen_count = fields.Integer(default=0, readonly=True, string="Orders compared")
    flagged_order_ids = fields.Many2many("relay.order", readonly=True, string="Sent to review")
    finished_at = fields.Datetime(readonly=True)

    _one_running = models.UniqueIndex("(store_id) WHERE state = 'pending'", "A check is already running.")
    _due_idx = models.Index("(next_attempt_at, id) WHERE state = 'pending'")

    _job_cron = "order_relay.cron_scans"

    @api.model
    def _start(self, store_id, kind):
        """Open a scan, or return the one already running for this store."""
        running = self.search([("store_id", "=", store_id), ("state", "=", "pending")])
        if running:
            running._wake()
            return running
        store = self.env["relay.store"].browse(store_id)
        now = fields.Datetime.now()
        # The checkpoint is the end of the last *finished* window, so a failed scan cannot move it.
        checkpoint = self._checkpoint(store)
        start = checkpoint - timedelta(minutes=store.scan_overlap_minutes) if checkpoint else (
            now - timedelta(days=store.scan_lookback_days))
        # modified_before is exclusive; one extra second makes a manual check include "just now".
        end = now + timedelta(seconds=1) if kind == "manual" else now - SCHEDULED_GRACE
        scan = self.create({
            "store_id": store_id,
            "kind": kind,
            "requested_by": self.env.context.get("relay_actor_id") or self.env.uid,
            "window_start": start,
            "window_end": max(start, min(end, start + MAX_WINDOW)),
        })
        self._wake()
        return scan

    @api.model
    def _checkpoint(self, store):
        return self.search(
            [("store_id", "=", store.id), ("state", "=", "done")], order="window_end desc", limit=1).window_end

    @api.model
    def _schedule(self):
        """Scheduled entry point: start the checks that are due, then work on whatever is running."""
        now = fields.Datetime.now()
        for store in self.env["relay.store"].search([]):
            latest = self.search([("store_id", "=", store.id)], limit=1)
            if store.has_credentials and (
                    not latest or latest.create_date <= now - timedelta(minutes=store.scan_interval_minutes)):
                in_new_transaction(
                    store._as_engine().env, lambda env, _, store_id=store.id: env[self._name]._start(store_id, "scheduled"))
        self._drain()

    def _perform(self, attempt):
        """Handle one page. The cursor is saved with the page, so an interruption repeats at most one."""
        store = self.store_id
        after = (self.cursor_at or self.window_start) - timedelta(seconds=1)
        with store._client() as client:
            page = client.list_modified_orders(
                after, self.window_end, exclude=self.cursor_ids or (), limit=store.scan_page_size)
        flagged_ids, handled = [], 0
        stop_at = time.monotonic() + PAGE_BUDGET_SECONDS
        for payload in page:
            if handled and time.monotonic() > stop_at:
                break  # save what is done; the next run starts right after it
            external_id = snap.external_id(payload.get("id"))
            if self._differs(payload, external_id):
                flagged_ids += self._review(external_id)
            handled += 1
        whole, page = handled == len(page), page[:handled]
        values = {
            "pages": self.pages + 1, "seen_count": self.seen_count + len(page), "attempts": 0, "last_error": False,
            "flagged_order_ids": [Command.link(order_id) for order_id in flagged_ids],
        }
        if whole and len(page) < store.scan_page_size:
            values.update(state="done", finished_at=fields.Datetime.now())
        else:
            stamps = [snap.parse_gmt(p.get("date_modified_gmt"), "date_modified_gmt") for p in page]
            last = max(stamps)
            at_last = [p["id"] for p, stamp in zip(page, stamps, strict=True) if stamp == last]
            carried = self.cursor_ids or [] if self.cursor_at == last else []
            values.update(cursor_at=last, cursor_ids=carried + at_last, next_attempt_at=fields.Datetime.now())
        # A new transaction, because this one began before the flagged orders were committed.
        in_new_transaction(self.env, lambda env, _: env[self._name].browse(self.id).write(values))

    def _differs(self, payload, external_id):
        """Cheap comparison against the listing, to avoid re-reading orders that are in agreement."""
        order = self.env["relay.order"].search([
            ("store_id", "=", self.store_id.id), ("external_id", "=", external_id)])
        try:
            source = snap.parse_order(payload)
        except snap.InvalidOrder:
            return True
        if not order or order.issue_code:
            return True
        if order.sale_order_id or order.state == "closed":
            return source.status != order.source_status or source.fingerprint != order.fingerprint
        return source.status != order.source_status or source.status == "processing"

    def _review(self, external_id):
        """Assess one order in its own short transaction; return [order id] if a person must look at it.

        The list could be read, so a failure here is about this order. It may be temporary, which is why the
        page is tried again. After the last attempt the order goes to a person, and the check goes on without it.
        """
        def work(env, _attempt):
            store = env["relay.store"].browse(self.store_id.id)
            orders = env["relay.order"]
            outcome, _message = orders._synchronize(store, external_id, "scan")
            return orders._lock_or_create(store, external_id).ids if outcome == "review" else []
        try:
            return in_new_transaction(self.env, work)
        except StoreError as error:
            if self.attempts < self.store_id.max_attempts:
                raise
            message = f"Every other order could be checked, but not this one: {error}"

        def give_up(env, _attempt):
            order = env["relay.order"]._lock_or_create(env["relay.store"].browse(self.store_id.id), external_id)
            order._raise_issue("store_unreachable", message)
            return order.ids
        return in_new_transaction(self.env, give_up)

    def _exhausted(self, message, unexpected):
        """The state is visible on the store; the next check starts again from the old checkpoint."""
        self.finished_at = fields.Datetime.now()
