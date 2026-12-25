from odoo import SUPERUSER_ID, api, fields, models
from odoo.exceptions import UserError
from odoo.fields import Domain

from ..services.snapshot import digest
from ..services.woo_client import StoreError
from .relay_issue import ALL_ISSUES, ISSUES, MAPPING_ISSUES, PRIORITY
from .relay_store import GROUP_OPERATOR, GROUP_SUPERVISOR, authorize

QUEUE_LIMIT = 40
TIMELINE_LIMIT = 60

# What kind of trouble a problem means, so that the queue can be scanned. Everything else only blocks an import.
SEVERITY = {
    **dict.fromkeys(["source_missing", "source_invalid", "store_unreachable", "internal_error"], "error"),
    **dict.fromkeys(["status_conflict", "source_changed", "completed_early", "delivery_mismatch", "outbound_failed"], "conflict"),
    "missing": "ready",
}


class RelayOrder(models.Model):
    """Everything the Order Exceptions screen may ask for.

    Each public method is reachable over RPC, so each authorizes the caller itself. Reads use the
    caller's rights. Changes go through ``_engine()``, which switches to the integration user.
    """

    _inherit = "relay.order"

    def _engine(self):
        self.ensure_one()
        return self.store_id._as_engine().env["relay.order"].browse(self.id)

    # -- Reading --------------------------------------------------------------------------------
    @api.model
    @api.readonly
    def get_workspace(self, search="", issue=None, limit=QUEUE_LIMIT):
        """Queue, counters and store status. Counters use the very domains their links open."""
        self.check_access("read")
        domain = Domain("issue_code", "!=", False)
        review_count = self.search_count(domain)
        oldest = self.search(domain, limit=1, order="issue_since, id")
        # An order with two problems is found under both, so these can add up to more than the orders waiting.
        groups = dict(self.env["relay.issue"]._read_group([], ["code"], ["__count"]))
        if issue in PRIORITY:
            domain &= Domain("issue_ids.code", "=", issue)
        if search := str(search or "").strip()[:64]:
            # "any!" matches the sale without access to sales: viewers already see its number on their own orders.
            domain &= (
                Domain("number", "ilike", search) | Domain("external_id", "=", search)
                | Domain("sale_order_id", "any!", Domain("name", "ilike", search))
                | Domain("line_ids.sku", "ilike", search))
        orders = self.search(domain, limit=max(1, min(int(limit), 200)), order="issue_since, id")
        progress = [
            ("In fulfillment", [("state", "=", "open"), ("issue_code", "=", False)]),
            ("Store update queued", [("state", "=", "delivered"), ("issue_code", "=", False)]),
            ("Completed", [("state", "=", "completed"), ("issue_code", "=", False)]),
        ]
        return {
            "orders": [order._queue_card() for order in orders],
            "matching": self.search_count(domain),
            "issues": [
                {"code": code, "label": label, "count": groups.get(code, 0)}
                for code, label in ISSUES if groups.get(code) or code == issue],
            "review_count": review_count,
            "oldest": {
                "id": oldest.id, "title": f"#{oldest.number or oldest.external_id}",
                "since": fields.Datetime.to_string(oldest.issue_since)} if oldest else None,
            "progress": [
                {"label": label, "count": self.search_count(domain_), "domain": domain_} for label, domain_ in progress],
            "stores": [self._store_card(store) for store in self.env["relay.store"].search([])],
            "can_operate": self.env.user.has_group(GROUP_OPERATOR),
            "can_supervise": self.env.user.has_group(GROUP_SUPERVISOR),
        }

    def _queue_card(self):
        return {
            "id": self.id,
            "title": f"#{self.number or self.external_id}",
            "store": self.store_id.name,
            "total": self.source_total,
            "currency": self.source_currency or self.currency_id.name,
            "issue": self.issue_code,
            "issue_label": dict(ISSUES).get(self.issue_code, ""),
            "severity": SEVERITY.get(self.issue_code, "blocked") if self.issue_code else "",
            "detail": self.issue_detail or "",
            "since": fields.Datetime.to_string(self.issue_since),
            "next_action": self.next_action,
            "fix_requested": bool(self.fix_requested_by),
            "more_issues": max(0, len(self.issue_ids) - 1),
        }

    @api.model
    def _store_card(self, store):
        Scan = self.env["relay.scan"]
        scan = Scan.search([("store_id", "=", store.id)], limit=1)
        # A failed or running check says nothing about how old the last complete comparison is.
        last_done = scan if scan.state == "done" else Scan.search([("store_id", "=", store.id), ("state", "=", "done")], limit=1)
        return {
            "id": store.id,
            "name": store.name,
            "has_credentials": store.has_credentials,
            "can_configure": store.has_access("write"),
            "last_done_at": fields.Datetime.to_string(last_done.finished_at),
            "scan": {
                "id": scan.id,
                "state": scan.state,
                "error": scan.last_error or "",
                "started_at": fields.Datetime.to_string(scan.create_date),
                "finished_at": fields.Datetime.to_string(scan.finished_at),
                "seen": scan.seen_count,
                "flagged": scan.flagged_order_ids.ids,
            } if scan else None,
        }

    @api.readonly
    def get_detail(self):
        self.ensure_one()
        self.check_access("read")
        return self._detail()

    def _detail(self):
        sale = self.sale_order_id
        return {
            **self._queue_card(),
            "issues": [{
                "code": issue.code, "label": dict(ISSUES)[issue.code], "detail": issue.detail,
                "severity": SEVERITY.get(issue.code, "blocked"),
                "next_action": issue.next_action, "since": fields.Datetime.to_string(issue.since),
            } for issue in self.issue_ids._by_priority()],
            "state": self.state,
            "state_label": dict(self._fields["state"].selection)[self.state],
            "source_status": self.source_status or "",
            "source_modified_at": fields.Datetime.to_string(self.source_modified_at),
            "store_url": f"{self.store_id.admin_url.rstrip('/')}/wp-admin/admin.php?page=wc-orders&action=edit&id={self.external_id}"
            if self.store_id.admin_url else "",
            "sale": {"id": sale.id, "name": sale.sudo().name, "can_open": sale.has_access("read")} if sale else None,
            "warehouse": self.store_id.sudo().warehouse_id.name,
            "fix_note": self.fix_note or "",
            "fix_requested_by": self.fix_requested_by.sudo().name or "",
            "actions": self._available_actions(),
            **self._engine()._native_figures(),
            "timeline": self._timeline(),
        }

    def _native_figures(self):
        """Quantities and transfers from Odoo's own documents, read with the integration user's rights.

        Viewers without Sales or Inventory access may see these numbers for orders they can already read;
        opening the documents still needs the corresponding Odoo access.
        """
        sale, warehouse = self.sale_order_id, self.store_id.warehouse_id
        lines = []
        for line in self.line_ids:
            product = line.product_id.with_context(warehouse_id=warehouse.id)
            sale_lines = sale.order_line.filtered(lambda item, product=product: product and item.product_id == product)
            open_moves = sale_lines.move_ids.filtered(lambda m: m.state not in ("done", "cancel"))
            lines.append({
                "id": line.id,
                "sku": line.sku or "",
                "name": line.name or "",
                "quantity": line.quantity,
                "product_id": product.id,
                "product": product.display_name if product else "",
                "ordered": sum(sale_lines.mapped("product_uom_qty")),
                "reserved": sum(open_moves.mapped("quantity")),
                "delivered": sum(sale_lines.mapped("qty_delivered")),
                "on_hand": product.qty_available if product else 0,
                "free": product.free_qty if product else 0,
            })
        states = dict(self.env["stock.picking"]._fields["state"]._description_selection(self.env))
        return {
            "lines": lines,
            "transfers": [
                {"id": p.id, "name": p.name, "state": p.state, "state_label": states[p.state]} for p in sale.picking_ids],
        }

    def _timeline(self):
        """Business history and notifications, newest first."""
        entries = [{
            "key": f"log-{log.id}", "rank": (1, log.id), "at": fields.Datetime.to_string(log.create_date), "kind": log.kind,
            "text": log.message, "by": "Automatic" if log.actor_id.id == SUPERUSER_ID else log.actor_id.sudo().name,
        } for log in self.log_ids[:TIMELINE_LIMIT]]
        outcomes = dict(self.env["relay.event"]._fields["outcome"].selection)
        entries += [{
            "key": f"event-{event.id}", "rank": (0, event.id), "at": fields.Datetime.to_string(event.received_at), "kind": "notification",
            "text": f"{event.topic}: {outcomes.get(event.outcome, 'Queued')}. {event.message or event.last_error or ''}".strip(),
            "by": f"Delivery {event.delivery_id[:12]}",
        } for event in self.event_ids[:TIMELINE_LIMIT]]
        entries.sort(key=lambda entry: (entry["at"], entry.pop("rank")), reverse=True)
        return entries[:TIMELINE_LIMIT]

    def _available_actions(self):
        """What this user may do now. The same rules are enforced again by each action."""
        operator = self.env.user.has_group(GROUP_OPERATOR)
        supervisor = self.env.user.has_group(GROUP_SUPERVISOR)
        issue, unbound = self.issue_code, not self.sale_order_id
        unmapped = bool(MAPPING_ISSUES & set(self.issue_ids.mapped("code")))
        return {
            "preview": operator and unbound and bool(issue) and issue != "existing_sale",
            "check": operator and bool(issue) and not (unbound and issue != "existing_sale"),
            "request_fix": operator and not supervisor and unmapped and not self.fix_requested_by,
            "map": supervisor and unmapped,
            "link_sale": supervisor and issue == "existing_sale",
            "retry_store_update": operator and issue == "outbound_failed" and self.state == "delivered",
            "close": supervisor and bool(issue),
        }

    # -- Deciding -------------------------------------------------------------------------------
    def _guarded(self, group, work):
        """Authorize, run ``work`` on the engine's view of this order, return the refreshed detail."""
        self.ensure_one()
        authorize(self, group)
        try:
            status, message = work(self._engine()._lock())
        except StoreError as error:
            raise UserError(self.env._("The store could not be read, so nothing changed. %s", error)) from error
        self.env.invalidate_all()
        return {"status": status, "message": message, "detail": self._detail()}

    def _plan_digest(self, source, assessment):
        """Identifies the evidence a person approves: the store's content and the exact planned result."""
        return digest({
            "source": source.fingerprint,
            "status": source.status,
            "partner": assessment.partner_id,
            "warehouse": self.store_id.warehouse_id.id,
            "products": {line_id: product.id for line_id, product in assessment.products.items()},
        })

    def action_preview(self):
        """Read the store again and show what an import would do. Creates no sale and reserves nothing."""
        user = self.env.user

        def work(order):
            if order.sale_order_id:
                return "no_change", f"Already imported as {order.sale_order_id.name}"
            source = order._read_source()
            if source is None:
                return "review", order.issue_detail
            order._observe(source)
            assessment = order._assess(source)
            if assessment.decision != "import":
                return order._settle_without_sale(source, assessment)
            if order.issue_code != "missing":
                order._report(ALL_ISSUES, [("missing", "The earlier problem is solved; the order is ready to import")])
            order.preview_ids.filtered(lambda p: p.state == "open").write({"state": "stale"})
            preview = self.env["relay.preview"].with_env(order.env).create({
                "order_id": order.id, "digest": order._plan_digest(source, assessment), "requested_by": user.id})
            return "ready", preview.id

        result = self._guarded(GROUP_OPERATOR, work)
        if result["status"] == "ready":
            result.update(preview_id=result["message"], message=self.env._("Ready to import. Nothing has changed yet."))
        return result

    def action_approve(self, preview_id, reason=""):
        """Import after approval, but only if a fresh read still gives the result that was approved."""
        user = self.env.user

        def work(order):
            if order.sale_order_id:
                return "no_change", f"Already imported as {order.sale_order_id.name}; nothing was added"
            preview = order.env["relay.preview"].browse(int(preview_id)).exists()
            source = order._read_source()
            if source is None:
                return "review", order.issue_detail
            order._observe(source)
            assessment = order._assess(source)
            if assessment.decision != "import":
                (preview & order.preview_ids).write({"state": "stale"})
                return order._settle_without_sale(source, assessment)
            if not preview._is_usable(order) or preview.digest != order._plan_digest(source, assessment):
                (preview & order.preview_ids).write({"state": "stale"})
                return "stale", "Something changed since the preview. Nothing was imported; preview again."
            status, message = order._import(source, assessment)
            if status == "imported":
                preview.write({
                    "state": "applied", "decided_by": user.id, "decided_at": fields.Datetime.now(),
                    "reason": str(reason or "")[:200], "sale_order_id": order.sale_order_id.id})
                order._log(f"Import approved{': ' + preview.reason if preview.reason else ''}", "person")
            return status, message

        return self._guarded(GROUP_OPERATOR, work)

    def action_check(self):
        """Compare both sides again. Clears the review only if they really agree."""
        def work(order):
            outcome = order._synchronize(order.store_id, order.external_id, "check")
            if "delivery_mismatch" not in order.issue_ids.mapped("code"):
                return outcome
            order._evaluate_delivery()
            if order.issue_code:
                return "review", order.issue_detail
            return "no_change", "Both sides agree again"
        return self._guarded(GROUP_OPERATOR, work)

    def action_request_fix(self, note=""):
        user = self.env.user

        def work(order):
            if not MAPPING_ISSUES & set(order.issue_ids.mapped("code")):
                return "no_change", "There is no mapping to fix"
            order.write({"fix_requested_by": user.id, "fix_note": str(note or "")[:200]})
            order._log(f"Asked a supervisor for a mapping{': ' + order.fix_note if order.fix_note else ''}", "person")
            return "requested", "A supervisor can now see this request"
        return self._guarded(GROUP_OPERATOR, work)

    def action_map_product(self, line_id, product_id):
        """Create the missing mapping with the supervisor's own rights, so record rules apply to it."""
        self.ensure_one()
        authorize(self, GROUP_SUPERVISOR)
        line = self.line_ids.filtered(lambda item: item.id == line_id)
        if not line or line.product_id:
            raise UserError(self.env._("This line does not need a mapping."))
        mapping = self.env["relay.product.map"].create({
            "store_id": self.store_id.id, "external_product_id": line.external_product_id,
            "external_variation_id": line.external_variation_id, "external_sku": line.sku, "product_id": int(product_id)})

        def work(order):
            order.line_ids.browse(line.id).product_id = mapping.product_id
            order._log(f"Mapped {line.sku or line.name} to {mapping.product_id.display_name}", "person")
            return order._after_mapping()
        return self._guarded(GROUP_SUPERVISOR, work)

    def action_map_customer(self, partner_id):
        self.ensure_one()
        authorize(self, GROUP_SUPERVISOR)
        partner = self.env["res.partner"].browse(int(partner_id))

        def work(order):
            source = order._read_source()
            if source is None:
                return "review", order.issue_detail
            self.env["relay.customer.map"].create({
                "store_id": self.store_id.id, "external_customer_id": source.customer_id, "partner_id": partner.id})
            order._log(f"Mapped store customer {source.customer_id} to an Odoo contact", "person")
            return order._after_mapping()
        return self._guarded(GROUP_SUPERVISOR, work)

    def _after_mapping(self):
        """Look at the order again, so the solved problem is gone and only what is still open is shown."""
        try:
            self._synchronize(self.store_id, self.external_id, "check")
        except (StoreError, UserError):  # nothing was written yet; the mapping is right either way
            return "mapped", "Mapping saved. The store could not be read, so preview the import later."
        return "mapped", " ".join(filter(None, ["Mapping saved.", self.next_action]))

    def action_link_sale(self):
        """Adopt an existing sale, but only if it already asks for exactly what the store asks for."""
        def work(order):
            sale = order._find_unlinked_sale()
            if order.sale_order_id or not sale:
                return "no_change", "There is no unlinked sale with this reference"
            source = order._read_source()
            if source is None:
                return "review", order.issue_detail
            order._observe(source)
            if order._unsupported_amounts(source) or not order._sale_matches(sale):
                return "review", f"{sale.name} differs from the store order in products, quantities or total"
            if not order._customer_matches(source, sale):
                return "review", (
                    f"{sale.name} is not for the contact of store customer {source.customer_id}. "
                    "Correct the sale or the customer mapping first")
            order._report(ALL_ISSUES)
            order.write({"sale_order_id": sale.id, "state": "open", "fingerprint": source.fingerprint, "closed_by_id": False})
            order._log(f"Linked existing sale {sale.name}", "person")
            order._compare_with_sale(source)
            order._evaluate_delivery()
            return "linked", ". ".join(filter(None, [
                f"Linked to {sale.name}; no new sale was created", order.issue_detail]))
        return self._guarded(GROUP_SUPERVISOR, work)

    def action_retry_store_update(self):
        def work(order):
            if order.state != "delivered" or order.issue_code != "outbound_failed":
                return "no_change", "There is no failed store update"
            order.env["relay.outbound"]._enqueue(order)
            order._report({"outbound_failed"})
            order._log("Store update queued again", "person")
            return "queued", "The store update is queued"
        return self._guarded(GROUP_OPERATOR, work)

    def action_close(self, reason):
        """End automation for this order. Leaves the sale, the stock and the store untouched."""
        user = self.env.user
        reason = str(reason or "").strip()[:200]
        if not reason:
            raise UserError(self.env._("Give a reason, so the next person understands this decision."))

        def work(order):
            if not order.issue_code:
                return "no_change", "Only orders in review can be closed"
            try:
                source = order._read_source()
            except StoreError:  # a store that is gone must not keep its orders in the queue for ever
                source = None
            order._report(ALL_ISSUES)
            order.write({
                "state": "closed", "closed_by_id": user.id,
                "fingerprint": source.fingerprint if source else order.fingerprint})
            order._log(f"Closed without further automation: {reason}", "person")
            return "closed", "Closed. Later changes in the store will bring it back for review."
        return self._guarded(GROUP_SUPERVISOR, work)
