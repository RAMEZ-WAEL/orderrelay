from freezegun import freeze_time
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from .common import RelayCase

TWO_LINES = [(501, 0, 1, "12.50"), (502, 0, 3, "3.20")]


@tagged("post_install", "-at_install", "order_relay")
class TestMappingRecovery(RelayCase):
    """A05 and A06: preview, approval and the unmapped second line."""

    def blocked(self):
        order = self.import_order(lines=TWO_LINES)
        self.assertEqual((order.issue_code, order.sale_order_id.id), ("product_unmapped", False))
        return order

    def map_pen(self, order):
        line = order.line_ids.filtered(lambda item: not item.product_id)
        return self.as_user(order, self.supervisor).action_map_product(line.id, self.pen.id)

    def test_operator_asks_supervisor_maps_order_imports_once(self):
        order = self.blocked()
        self.assertEqual(self.preview(order)["status"], "review")
        with self.assertRaises(AccessError):
            self.as_user(order, self.operator).action_map_product(order.line_ids[1].id, self.pen.id)
        self.as_user(order, self.operator).action_request_fix("new pen")
        self.assertEqual(order.fix_requested_by, self.operator)

        self.map_pen(order)
        preview = self.preview(order)
        self.assertEqual(preview["status"], "ready")
        self.assertFalse(self.sales(), "a preview has no fulfillment effect")
        self.assertEqual(self.stock(self.pen), (10, 0, 10))

        result = self.approve(order, preview)
        self.assertEqual(result["status"], "imported")
        lines = order.sale_order_id.order_line
        self.assertEqual({line.product_id: line.product_uom_qty for line in lines}, {self.notebook: 1, self.pen: 3})
        self.assertEqual(order.sale_order_id.amount_total, 22.10)

        again = self.approve(order, preview)
        self.assertEqual((again["status"], len(self.sales())), ("no_change", 1))
        record = order.preview_ids.filtered(lambda p: p.state == "applied")
        self.assertEqual((record.decided_by, record.reason, record.sale_order_id), (self.operator, "checked", order.sale_order_id))
        self.assertTrue(record.decided_at)

    def test_approval_is_refused_when_the_store_changed(self):
        order = self.blocked()
        self.map_pen(order)
        preview = self.preview(order)
        self.shop.set_quantity(100, 1, 4)
        self.assertEqual(self.approve(order, preview)["status"], "stale")
        self.assertFalse(self.sales())
        self.assertEqual(self.approve(order, self.preview(order))["status"], "imported")
        self.assertEqual(sum(order.sale_order_id.order_line.mapped("product_uom_qty")), 5)

    def test_approval_is_refused_when_the_mapping_changed(self):
        order = self.blocked()
        self.map_pen(order)
        preview = self.preview(order)
        other = self.make_product(self.env, self.main, "Other pen", 900, stock=9, mapped=False)
        self.env["relay.product.map"].search([("external_product_id", "=", "502")]).product_id = other
        self.assertEqual(self.approve(order, preview)["status"], "stale")
        self.assertFalse(self.sales())

    def test_approval_is_refused_when_the_order_became_unsupported(self):
        order = self.blocked()
        self.map_pen(order)
        for change, code in [({"currency": "EUR"}, "currency_unsupported"), ({"currency": "USD", "total": "99.00"}, "total_mismatch")]:
            self.shop.change(100, currency="USD", total="22.10")
            preview = self.preview(order)
            self.shop.change(100, **change)
            self.assertEqual(self.approve(order, preview)["status"], "review")
            self.assertEqual(order.issue_code, code)
        self.assertFalse(self.sales())

    def test_preview_expires_and_belongs_to_one_order(self):
        order = self.blocked()
        self.map_pen(order)
        preview = self.preview(order)
        other = self.import_order(101, lines=[(501, 0, 20, "12.50")])
        self.store.shortfall_policy = "backorder"
        self.assertEqual(self.approve(other, preview)["status"], "stale")
        with freeze_time("2099-01-01"):
            self.assertEqual(self.approve(order, preview)["status"], "stale")
        self.assertFalse(self.sales())

    def test_unreachable_store_changes_nothing(self):
        order = self.blocked()
        self.shop.fail(503)
        with self.assertRaisesRegex(UserError, "could not be read"):
            self.preview(order)

    def test_customer_mapping(self):
        order = self.import_order(customer=55)
        self.assertEqual(order.issue_code, "customer_unmapped")
        self.as_user(order, self.supervisor).action_map_customer(self.partner.id)
        self.assertEqual(self.approve(order, self.preview(order))["status"], "imported")

    def test_lost_binding_is_reviewed_then_linked(self):
        sale = self.env["sale.order"].create({
            "company_id": self.company.id, "warehouse_id": self.warehouse.id, "partner_id": self.partner.id,
            "client_order_ref": "MAIN-100",
            "order_line": [(0, 0, {"product_id": self.notebook.id, "product_uom_qty": 2, "price_unit": 12.5})]})
        sale.action_confirm()
        order = self.import_order()
        self.assertEqual((order.issue_code, len(self.sales())), ("existing_sale", 1))
        with self.assertRaises(AccessError):
            self.as_user(order, self.operator).action_link_sale()
        self.assertEqual(self.as_user(order, self.supervisor).action_link_sale()["status"], "linked")
        self.assertEqual((order.sale_order_id, order.issue_code, len(self.sales())), (sale, False, 1))

    def test_different_existing_sale_is_not_linked(self):
        sale = self.env["sale.order"].create({
            "company_id": self.company.id, "partner_id": self.partner.id, "client_order_ref": "MAIN-100",
            "order_line": [(0, 0, {"product_id": self.notebook.id, "product_uom_qty": 5, "price_unit": 12.5})]})
        sale.action_confirm()
        order = self.import_order()
        self.assertEqual(self.as_user(order, self.supervisor).action_link_sale()["status"], "review")
        self.assertFalse(order.sale_order_id)

    def test_closed_order_comes_back_only_for_review(self):
        order = self.blocked()
        with self.assertRaises(UserError):
            self.as_user(order, self.supervisor).action_close("  ")
        self.as_user(order, self.supervisor).action_close("Handled by phone")
        self.assertEqual((order.state, order.issue_code), ("closed", False))
        self.map_pen_directly()
        self.notify(100)
        self.drain()
        self.assertEqual(order.state, "closed")
        self.shop.set_quantity(100, 1, 1)
        self.notify(100)
        self.drain()
        self.assertEqual((order.state, order.issue_code), ("new", "missing"))
        self.assertFalse(self.sales())

    def map_pen_directly(self):
        self.env["relay.product.map"].create({
            "store_id": self.store.id, "external_product_id": "502", "external_variation_id": "0", "product_id": self.pen.id})
