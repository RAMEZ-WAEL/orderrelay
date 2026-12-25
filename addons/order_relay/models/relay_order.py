from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from odoo import Command, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL, float_compare

from ..services import snapshot as snap
from ..services.woo_client import OrderNotFound, StoreUnavailable
from .relay_issue import ALL_ISSUES, ISSUES, MAPPING_ISSUES, SOURCE_ISSUES

CLOSED_STATUSES = {"cancelled", "refunded", "failed", "trash"}


@dataclass
class Assessment:
    """What should happen to an order that has no sale yet."""

    decision: str  # "import", "review", "wait" or "close"
    problems: list = field(default_factory=list)  # [(issue code, sentence)]
    products: dict = field(default_factory=dict)  # {external line id: product.product}
    partner_id: int = 0


class _NeedsReview(Exception):
    """Raised inside the import savepoint: undo the sale and explain why."""

    def __init__(self, problems):
        super().__init__(problems)
        self.problems = problems


class RelayOrder(models.Model):
    """The binding between one store order and at most one Odoo sale.

    Invariants, enforced by PostgreSQL rather than by convention:
      * UNIQUE(store_id, external_id): a store order has one row, however many workers see it first;
      * UNIQUE(sale_order_id): a sale belongs to one store order;
      * the sale is created in the same transaction that holds this row's lock.
    """

    _name = "relay.order"
    _description = "Store order"
    _check_company_auto = True
    _order = "issue_since desc nulls last, id desc"

    store_id = fields.Many2one("relay.store", required=True, readonly=True, ondelete="restrict")
    company_id = fields.Many2one(related="store_id.company_id", store=True)
    external_id = fields.Char(required=True, readonly=True, string="Store order ID")
    number = fields.Char(readonly=True, string="Store order")
    state = fields.Selection([
        ("new", "Not imported"),
        ("open", "In fulfillment"),
        ("delivered", "Delivered, store not updated"),
        ("completed", "Completed"),
        ("closed", "Closed"),
    ], default="new", required=True, readonly=True, index=True)

    source_status = fields.Char(readonly=True, string="Store status")
    source_modified_at = fields.Datetime(readonly=True, string="Changed in store")
    source_currency = fields.Char(readonly=True, string="Store currency")
    source_total = fields.Monetary(readonly=True, string="Store total")
    currency_id = fields.Many2one(related="store_id.currency_id")
    fingerprint = fields.Char(readonly=True, help="Commercial content the current Odoo sale was agreed against.")
    last_checked_at = fields.Datetime(readonly=True)
    line_ids = fields.One2many("relay.order.line", "order_id", readonly=True)

    issue_ids = fields.One2many("relay.issue", "order_id", readonly=True, string="Open problems")
    # The problem to solve first, stored for the queue's filters and index.
    issue_code = fields.Selection(ISSUES, compute="_compute_issue", store=True, string="Reason")
    issue_detail = fields.Char(compute="_compute_issue", store=True, string="Explanation")
    issue_since = fields.Datetime(compute="_compute_issue", store=True, string="Waiting since")
    next_action = fields.Char(compute="_compute_next_action")
    fix_requested_by = fields.Many2one("res.users", readonly=True, ondelete="restrict")
    fix_note = fields.Char(readonly=True)
    closed_by_id = fields.Many2one("res.users", readonly=True, ondelete="restrict")

    sale_order_id = fields.Many2one(
        "sale.order", readonly=True, check_company=True, ondelete="restrict", string="Odoo sale")
    picking_ids = fields.Many2many(
        "stock.picking", compute="_compute_picking_ids", compute_sudo=True, string="Transfers",
        groups="stock.group_stock_user")
    event_ids = fields.One2many("relay.event", "order_id", readonly=True)
    log_ids = fields.One2many("relay.log", "order_id", readonly=True)
    outbound_ids = fields.One2many("relay.outbound", "order_id", readonly=True)
    preview_ids = fields.One2many("relay.preview", "order_id", readonly=True)

    # No index on store_id or company_id alone: nearly every row has the same value, and without fresh statistics
    # PostgreSQL would read the whole table through them. This constraint also serves lookups by store.
    _identity = models.Constraint("UNIQUE(store_id, external_id)", "This store order is already known.")
    _one_order_per_sale = models.Constraint("UNIQUE(sale_order_id)", "This sale is linked to another store order.")
    _external_id_format = models.Constraint("CHECK(external_id ~ '^[1-9][0-9]*$')", "Invalid store order ID.")
    _review_queue_idx = models.Index("(company_id, issue_since) WHERE issue_code IS NOT NULL")

    # -- Display --------------------------------------------------------------------------------
    @api.depends("number", "external_id", "store_id")
    def _compute_display_name(self):
        for order in self:
            order.display_name = f"{order.store_id.name} #{order.number or order.external_id}"

    @api.depends("issue_ids.code", "issue_ids.detail", "issue_ids.since")
    def _compute_issue(self):
        for order in self:
            first = order.issue_ids._by_priority()[:1]
            order.issue_code, order.issue_detail = first.code, first.detail
            order.issue_since = min(order.issue_ids.mapped("since"), default=False)

    @api.depends("issue_code")
    def _compute_next_action(self):
        for order in self:
            order.next_action = order.issue_ids._by_priority()[:1].next_action

    @api.depends("sale_order_id")
    def _compute_picking_ids(self):
        for order in self:
            order.picking_ids = order.sale_order_id.picking_ids

    # -- Identity and locking -------------------------------------------------------------------
    @api.model
    def _lock_or_create(self, store, external_id):
        """Return the one row for this store order, locked until the transaction ends.

        ON CONFLICT DO NOTHING waits for a concurrent insert of the same key. If that transaction
        commits, REPEATABLE READ raises a serialization failure here and the caller retries with a
        snapshot in which the winner's sale is visible. If it rolls back, this insert proceeds.
        """
        external_id = snap.external_id(external_id)
        self.flush_model()
        self.env.cr.execute(SQL(
            """
            INSERT INTO relay_order (store_id, company_id, external_id, number, state,
                                     create_uid, write_uid, create_date, write_date)
            VALUES (%(store)s, %(company)s, %(external)s, %(external)s, 'new',
                    %(uid)s, %(uid)s, now() AT TIME ZONE 'UTC', now() AT TIME ZONE 'UTC')
            ON CONFLICT (store_id, external_id) DO NOTHING
            """,
            store=store.id, company=store.company_id.id, external=external_id, uid=self.env.uid,
        ), log_exceptions=False)  # losing a race is routine, not an error to report
        self.env.cr.execute(SQL(
            "SELECT id FROM relay_order WHERE store_id = %s AND external_id = %s FOR UPDATE",
            store.id, external_id,
        ), log_exceptions=False)
        order = self.browse(self.env.cr.fetchone()[0])
        order.invalidate_recordset()
        return order

    def _lock(self):
        """Hold the row until the transaction ends, and see everything the holder before did.

        A real UPDATE, because PostgreSQL then aborts a waiting transaction whose snapshot is older. After
        FOR UPDATE alone it would continue with the old picture if the holder before had changed nothing here.
        """
        self.ensure_one()
        self.flush_recordset()
        self.env.cr.execute(
            SQL("UPDATE relay_order SET write_date = write_date WHERE id = %s", self.id), log_exceptions=False)
        self.invalidate_recordset()
        return self

    # -- The one path every import and re-check takes -------------------------------------------
    @api.model
    def _synchronize(self, store, external_id, trigger):
        """Bring one order in line with the store and return (outcome, message).

        ``trigger`` is "webhook", "scan" (never imports) or "check" (a person asked; never imports).
        The store is read only after the row lock is held. Whoever applies a change last therefore
        also read last, whatever order the notifications arrived in.
        """
        order = self._lock_or_create(store, external_id)
        source = order._read_source()
        if source is None:
            return "review", order.issue_detail
        reopened = source.status == "processing" and order.source_status in CLOSED_STATUSES
        order._observe(source)
        if order.state == "closed" and source.fingerprint == order.fingerprint and not reopened and (
                order.sale_order_id or order.closed_by_id):
            return "no_change", f"Closed by {order.closed_by_id.name}" if order.closed_by_id else "Already closed"
        if order.sale_order_id:
            return order._compare_with_sale(source)
        if order.closed_by_id:
            trigger = "check"  # a person decided about this order, so a person must decide again
        assessment = order._assess(source)
        if assessment.decision == "import":
            if trigger == "webhook":
                return order._import(source, assessment)
            if trigger == "scan" and self.env["relay.event"].search_count([
                    ("store_id", "=", store.id), ("external_id", "=", external_id), ("state", "=", "pending")], limit=1):
                return "waiting", "A notification for this order is about to be processed"
            if order.closed_by_id:
                detail = f"{order.closed_by_id.name} closed this order earlier; import it only if it still needs a sale"
            elif order.issue_code not in (False, "missing"):
                detail = "The earlier problem is solved; the order is ready to import"
            else:
                detail = "The store has this order, but no notification led to a sale"
            return order._report(ALL_ISSUES, [("missing", detail)])
        return order._settle_without_sale(source, assessment)

    def _read_source(self):
        """Current order from the store, or None after opening a review for an unusable answer."""
        with self.store_id._client() as client:
            try:
                source = snap.parse_order(client.get_order(self.external_id))
            except OrderNotFound:
                self._raise_issue("source_missing", "The store no longer returns this order")
                return None
            except snap.InvalidOrder as error:
                self._raise_issue("source_invalid", f"The store order cannot be read: {error}")
                return None
        if source.external_id != self.external_id:
            self._raise_issue("source_invalid", "The store answered with a different order")
            return None
        if self.source_modified_at and source.modified_at < self.source_modified_at:
            # A lagging replica or cache. Retrying is right; accepting it would move state backward.
            raise StoreUnavailable("The store returned an older version than one already processed")
        return source

    def _observe(self, source):
        """Record what the store says now. Touches no sale and no stock."""
        self.env["relay.event"]._settle_failed(self)
        self.write({
            "number": source.number,
            "source_status": source.status,
            "source_modified_at": source.modified_at,
            "source_currency": source.currency,
            "source_total": float(source.total),
            "last_checked_at": fields.Datetime.now(),
        })
        products = self.env["relay.product.map"]._resolve(self.store_id, source.lines)
        existing = {line.external_line_id: line for line in self.line_ids}
        for line in source.lines:
            known = existing.pop(line.external_line_id, self.env["relay.order.line"])
            values = {
                "external_product_id": line.product_id,
                "external_variation_id": line.variation_id,
                "sku": line.sku,
                "name": line.name,
                "quantity": float(line.quantity),
                "total": float(line.total),
            }
            same_product = (known.external_product_id, known.external_variation_id) == line.product_key
            if not (self.sale_order_id and known.product_id and same_product):
                # An imported line keeps the product it was imported with, even if the mapping changes.
                values["product_id"] = products.get(line.product_key, self.env["product.product"]).id
            if not known:
                known.create({**values, "order_id": self.id, "external_line_id": line.external_line_id})
            elif changed := {k: v for k, v in values.items() if known._fields[k].convert_to_write(known[k], known) != v}:
                known.write(changed)
        for gone in existing.values():
            gone.unlink()

    # -- Orders without a sale ------------------------------------------------------------------
    def _assess(self, source):
        """Check everything that can be known before touching Odoo documents. Has no side effects."""
        store, currency = self.store_id, self.store_id.currency_id
        # First, because goods can still leave through that sale whatever the store order became.
        if duplicate := self._find_unlinked_sale():
            return Assessment("review", [(
                "existing_sale", f"{duplicate.name} already carries reference {duplicate.client_order_ref}")])
        if source.status in CLOSED_STATUSES:
            return Assessment("close")
        if source.status == "completed":
            if source.created_at < store.create_date:
                return Assessment("close")  # finished business from before the store was connected
            return Assessment("review", [(
                "completed_early", "The store order is already completed, but Odoo never delivered it")])
        if source.status != "processing":
            return Assessment("wait")

        problems = []
        if source.currency != currency.name:
            problems.append((
                "currency_unsupported", f"The order is in {source.currency}; this store is set up for {currency.name}"))
        if not source.lines:
            problems.append(("quantity_unsupported", "The order has no product lines"))
        products = self.env["relay.product.map"]._resolve(store, source.lines)
        unit = self.env.ref("uom.product_uom_unit")
        price_digits = self.env["decimal.precision"].precision_get("Product Price")
        resolved, needed = {}, defaultdict(float)
        for line in source.lines:
            label = line.sku or line.name or line.external_line_id
            product = products.get(line.product_key)
            if not product:
                problems.append(("product_unmapped", f"{label} (store product {_key(line)}) has no Odoo product"))
            elif not (product.active and product.is_storable and product.sale_ok):
                problems.append(("product_unusable", f"{label}: {product.display_name} is archived or not sellable stock"))
            elif product.uom_id != unit:
                problems.append(("product_unusable", f"{label}: {product.display_name} is not counted in units"))
            else:
                resolved[line.external_line_id] = product
                needed[product] += float(line.quantity)
            if line.quantity <= 0 or line.quantity != line.quantity.to_integral_value():
                problems.append(("quantity_unsupported", f"{label}: quantity {line.quantity} is not a whole number of units"))
            elif round(line.total / line.quantity, price_digits) * line.quantity != line.total:
                problems.append((
                    "total_mismatch", f"{label}: {line.total} cannot be split into {line.quantity} exact unit prices"))
        problems += self._unsupported_amounts(source)
        partner = self.env["relay.customer.map"].search([
            ("store_id", "=", store.id), ("external_customer_id", "=", source.customer_id)]).partner_id
        if not partner:
            problems.append(("customer_unmapped", f"Store customer {source.customer_id} has no Odoo contact"))
        if store.shortfall_policy == "hold":
            for product, quantity in needed.items():
                free = product.with_context(warehouse_id=store.warehouse_id.id).free_qty
                if float_compare(free, quantity, precision_rounding=unit.rounding) < 0:
                    problems.append((
                        "insufficient_stock",
                        f"{product.display_name}: {quantity:g} needed, {free:g} free in {store.warehouse_id.name}"))
        return Assessment("review" if problems else "import", problems, resolved, partner.id)

    @api.model
    def _unsupported_amounts(self, source):
        """Amounts the connector will not guess about. Every one of them stops the import."""
        problems = []
        charges = {
            "a shipping charge": source.shipping_total,
            "a discount": source.discount_total,
            "tax": source.total_tax + sum((line.total_tax for line in source.lines), Decimal(0)),
        }
        named = [f"{label} of {amount}" for label, amount in charges.items() if amount]
        if source.fee_count:
            named.append(f"a fee of {source.fee_total}")
        if source.coupon_count:
            named.append("a coupon")
        if source.refund_count:
            named.append("a refund")
        if any(line.subtotal != line.total for line in source.lines) and not source.discount_total:
            named.append("a line discount")
        if named:
            problems.append(("amounts_unsupported", f"The order contains {', '.join(named)}"))
        elif sum((line.total for line in source.lines), Decimal(0)) != source.total:
            lines_total = sum((line.total for line in source.lines), Decimal(0))
            problems.append(("total_mismatch", f"Lines add up to {lines_total}, the order says {source.total}"))
        return problems

    def _settle_without_sale(self, source, assessment):
        if assessment.decision == "review":
            return self._report(ALL_ISSUES, assessment.problems)
        self._report(ALL_ISSUES)
        if assessment.decision == "close":
            if self.state != "closed":
                self.write({"state": "closed", "fingerprint": source.fingerprint})
                self._log(f"Closed without a sale: the store order is {source.status}")
            return "closed", f"The store order is {source.status}; nothing to fulfill"
        self.state = "new"
        return "waiting", f"The store order is {source.status}; it is imported once it is processing"

    def _client_reference(self):
        return f"{self.store_id.code}-{self.external_id}"

    def _find_unlinked_sale(self):
        """A live sale that carries this order's reference but no binding, e.g. after a partial restore."""
        sales = self.env["sale.order"].search([
            ("company_id", "=", self.company_id.id),
            ("client_order_ref", "=", self._client_reference()),
            ("state", "!=", "cancel"),
        ])
        linked = self.search([("sale_order_id", "in", sales.ids)]).sale_order_id
        return (sales - linked)[:1]

    def _import(self, source, assessment):
        """Create and confirm the sale, or nothing at all."""
        try:
            with self.env.cr.savepoint():
                sale = self.env["sale.order"].create(self._prepare_sale(source, assessment))
                sale.action_confirm()
                if self.store_id.shortfall_policy == "hold":
                    # Some warehouses reserve later or only by hand. An order that needs its stock now cannot wait.
                    sale.order_line.move_ids._action_assign()
                if problems := self._verify_import(sale, source):
                    raise _NeedsReview(problems)
        except _NeedsReview as review:
            return self._report(ALL_ISSUES, review.problems)
        except UserError as error:
            return self._report(ALL_ISSUES, [("odoo_refused", " ".join(str(error).split())[:300])])
        self._report(ALL_ISSUES)
        self.write({"sale_order_id": sale.id, "state": "open", "fingerprint": source.fingerprint, "closed_by_id": False})
        message = f"Imported as {sale.name} with transfer {', '.join(sale.picking_ids.mapped('name'))}"
        self._log(message, "success")
        return "imported", message

    def _prepare_sale(self, source, assessment):
        store = self.store_id
        return {
            "company_id": store.company_id.id,
            "warehouse_id": store.warehouse_id.id,
            "partner_id": assessment.partner_id,
            "pricelist_id": store.pricelist_id.id,
            "client_order_ref": self._client_reference(),
            "origin": f"{store.name} #{source.number}",
            "date_order": source.created_at,
            "user_id": False,
            "order_line": [
                Command.create({
                    "product_id": assessment.products[line.external_line_id].id,
                    "product_uom_qty": float(line.quantity),
                    "price_unit": float(line.total / line.quantity),
                    "discount": 0,
                    # The store reported zero tax for this order; do not let defaults add any.
                    "tax_ids": [Command.clear()],
                })
                for line in source.lines
            ],
        }

    def _verify_import(self, sale, source):
        """Read back what Odoo actually produced before allowing it to be committed."""
        currency = self.store_id.currency_id
        if sale.currency_id != currency or currency.compare_amounts(sale.amount_total, float(source.total)):
            return [("total_mismatch", f"Odoo computes {sale.currency_id.name} {sale.amount_total:.2f}, the store says {source.total}")]
        if sale.state != "sale" or sale.warehouse_id != self.store_id.warehouse_id:
            return [("odoo_refused", "Odoo did not confirm the sale in the mapped warehouse")]
        moves = sale.order_line.move_ids
        ordered, planned = self._sum_by_product(sale.order_line), defaultdict(float)
        for move in moves:
            planned[move.product_id] += move.product_uom_qty
        if dict(planned) != ordered:
            return [("odoo_refused", "The warehouse transfer does not cover every line")]
        if self.store_id.shortfall_policy == "hold" and any(move.state != "assigned" for move in moves):
            return [("insufficient_stock", "Odoo could not reserve the stock; another order may have taken it in the meantime")]
        return []

    # -- Orders with a sale ---------------------------------------------------------------------
    def _sum_by_product(self, sale_lines, quantity="product_uom_qty"):
        totals = defaultdict(float)
        for line in sale_lines.filtered(lambda line: not line.display_type and line.product_id):
            totals[line.product_id] += line[quantity]
        return {product: total for product, total in totals.items() if total}

    def _source_by_product(self):
        totals = defaultdict(float)
        for line in self.line_ids:
            totals[line.product_id] += line.quantity
        return dict(totals)

    def _sale_matches(self, sale):
        """Does this sale ask for exactly what the store order asks for now?"""
        source = self._source_by_product()
        return (
            sale.state == "sale"
            and all(product for product in source)
            and self._sum_by_product(sale.order_line) == source
            and self.source_currency == sale.currency_id.name
            and not sale.currency_id.compare_amounts(sale.amount_total, self.source_total)
        )

    def _customer_matches(self, source, sale):
        """Is this sale for the contact of the store customer, or for another contact of the same company?

        A sale for the shared contact of all guests fits too: WooCommerce moves a guest's orders to the account that
        the guest opens later.
        """
        contacts = self.env["relay.customer.map"].search([
            ("store_id", "=", self.store_id.id), ("external_customer_id", "in", (source.customer_id, "0"))]).partner_id
        return sale.partner_id.commercial_partner_id in contacts.commercial_partner_id

    def _compare_with_sale(self, source):
        """The sale exists, so nothing here creates, edits or cancels it. Differences go to a person."""
        sale = self.sale_order_id
        delivered = sum(self._delivery()[0].values())
        if source.status in CLOSED_STATUSES:
            if sale.state == "cancel" and not delivered:
                self._report(ALL_ISSUES)
                self.write({"state": "closed", "fingerprint": source.fingerprint})
                self._log(f"Closed: cancelled in Odoo and {source.status} in the store", "success")
                return "closed", "Cancelled on both sides"
            problems = [("status_conflict", f"The store order is {source.status}, but " + (
                f"{delivered:g} unit(s) of {sale.name} were delivered" if delivered else f"{sale.name} is still active"))]
        else:
            problems = self._content_problems(source, sale)
            if not problems and self.state == "open" and self._delivery()[0] == self._source_by_product():
                self._evaluate_delivery()  # what the store asks for now has already been delivered
            problems += self._status_problems(source, sale)
        self._report(SOURCE_ISSUES, problems)
        if self.issue_code:
            return "review", self.issue_detail
        return "no_change", f"Already linked to {sale.name}"

    def _status_problems(self, source, sale):
        if sale.state == "cancel":
            return [("status_conflict", f"The store order is {source.status}, but {sale.name} is cancelled in Odoo")]
        if source.status == "completed":
            if self.state in ("delivered", "completed"):
                return []
            return [("completed_early", f"The store order is completed, but {sale.name} is not fully delivered")]
        if source.status != "processing":
            return [("status_conflict", f"The store order went back to {source.status} after {sale.name} was confirmed")]
        if self.state == "completed":
            return [("status_conflict", "The store order was reopened after it had been completed")]
        if self.state == "closed":
            return [("status_conflict", "The store order changed after it was closed in Odoo")]
        return []

    def _content_problems(self, source, sale):
        """Compare the store order with the sale itself, not only with what the store said before.

        New content is accepted only if the sale already asks for the same and nothing was charged or refunded.
        """
        changed = source.fingerprint != self.fingerprint
        problems = self._unsupported_amounts(source) if changed else []
        if sale.state == "cancel":
            return problems  # there is nothing to compare; the status says it all
        if not self._sale_matches(sale):
            problems.append(("source_changed", f"The store order and {sale.name} do not match"))
        if changed and not self._customer_matches(source, sale):
            problems.append((
                "source_changed",
                f"The store order now belongs to store customer {source.customer_id}, but {sale.name} is for another contact"))
        if changed and not problems:
            self.fingerprint = source.fingerprint
            self._log(f"{sale.name} matches the changed store order")
        return problems

    # -- Fulfillment (called from native transfers) ---------------------------------------------
    @api.model
    def _transfers_changed(self, sales):
        """React to finished or cancelled transfers of linked sales, in the warehouse user's transaction.

        Elevated only to find the binding; the work itself runs as the integration user. Warehouse staff
        need no OrderRelay role.
        """
        for order in self.sudo().search([("sale_order_id", "in", sales.ids)]):
            engine = order.store_id._as_engine()
            engine.env["relay.order"].browse(order.id)._lock()._evaluate_delivery()

    def _delivery(self):
        """Native figures only: delivered quantities from sale lines, open work from transfers.

        Picking and packing count as open work, because their delivery is created only afterwards.
        """
        sale = self.sale_order_id
        return self._sum_by_product(sale.order_line, "qty_delivered"), sale.picking_ids.filtered(
            lambda p: p.picking_type_code != "incoming" and p.state not in ("done", "cancel"))

    def _evaluate_delivery(self):
        if self.state in ("closed", "new"):
            return
        delivered, open_transfers = self._delivery()
        if delivered == self._source_by_product():
            self._report({"delivery_mismatch"})
            if self.state == "open":
                self.state = "delivered"
                self._log(f"{self.sale_order_id.name} is fully delivered; the store update is queued", "success")
                self.env["relay.outbound"]._enqueue(self)
            return
        count, wanted = sum(delivered.values()), sum(line.quantity for line in self.line_ids)
        if self.state == "delivered":
            self.state = "open"
        if open_transfers:
            self._report({"delivery_mismatch"})
            self._log(f"{count:g} of {wanted:g} units delivered; {', '.join(open_transfers.mapped('name'))} is still open")
            return
        self._raise_issue(
            "delivery_mismatch", f"Odoo delivered {count:g} units, the store order asks for {wanted:g}, and no transfer is open")

    # -- Issues and history ---------------------------------------------------------------------
    def _report(self, scope, problems=()):
        """Make the open problems within ``scope`` exactly ``problems`` [(code, sentence)].

        ``scope`` names what the caller was able to check. Problems outside it stay open, because the caller
        cannot know whether they are solved.
        """
        found = defaultdict(list)
        for code, sentence in problems:
            found[code].append(sentence)
        if unexpected := found.keys() - scope:
            raise ValueError(f"Reported outside its scope: {unexpected}")
        known = {issue.code: issue for issue in self.issue_ids if issue.code in scope}
        self.env["relay.issue"].browse(issue.id for code, issue in known.items() if code not in found).unlink()
        if found and self.state == "closed":
            # closed_by_id stays: until a person decides again, nothing may be imported automatically.
            finished = any(update.state == "done" for update in self.outbound_ids)
            self.state = "completed" if finished else "open" if self.sale_order_id else "new"
        for code, sentences in found.items():
            detail = "; ".join(sentences)[:500]
            if code not in known:
                known[code] = self.env["relay.issue"].create({"order_id": self.id, "code": code, "detail": detail})
            elif known[code].detail != detail:
                known[code].detail = detail
            else:
                continue
            self._log(detail, "warning")
        if self.fix_requested_by and not MAPPING_ISSUES & set(self.issue_ids.mapped("code")):
            self.write({"fix_requested_by": False, "fix_note": False})
        return ("review" if found else "no_change"), self.issue_detail or ""

    def _raise_issue(self, code, detail):
        """Open or refresh one problem and leave all others as they are."""
        return self._report({code}, [(code, detail)])

    def _log(self, message, kind="info"):
        self.env["relay.log"].create({
            "order_id": self.id, "message": message, "kind": kind,
            "actor_id": self.env.context.get("relay_actor_id") or self.env.uid,
        })


def _key(line):
    return line.product_id if line.variation_id == "0" else f"{line.product_id}/{line.variation_id}"
