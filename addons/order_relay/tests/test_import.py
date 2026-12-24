from odoo.exceptions import UserError
from odoo.tests import Form, tagged

from .common import RelayCase


@tagged("post_install", "-at_install", "order_relay")
class TestImport(RelayCase):
    """A03, A06, A07: what one store order may and may not do to Odoo."""

    def test_order_becomes_one_reserved_sale(self):
        order = self.import_order(lines=[(501, 0, 2, "12.50")])
        sale = order.sale_order_id
        self.assertEqual((order.state, order.issue_code, sale.state), ("open", False, "sale"))
        self.assertEqual((sale.amount_total, sale.warehouse_id, sale.partner_id), (25.0, self.warehouse, self.partner))
        self.assertEqual(sale.client_order_ref, "MAIN-100")
        self.assertEqual(sale.create_uid, self.integration, "imports run as the integration user")
        self.assertEqual(sale.picking_ids.mapped("state"), ["assigned"])
        self.assertEqual(self.stock(), (10, 2, 8))

    def test_sales_can_be_filtered_by_their_store_order(self):
        order = self.import_order()
        manual = self.env["sale.order"].create({"partner_id": self.partner.id, "company_id": self.company.id})
        sales = self.env["sale.order"].with_user(self.operator)
        mine = [("company_id", "=", self.company.id)]
        self.assertEqual(sales.search([*mine, ("relay_order_id", "=", order.id)]), order.sale_order_id)
        self.assertEqual(sales.search([*mine, ("relay_order_id", "!=", False)]), order.sale_order_id)
        self.assertEqual(sales.search([*mine, ("relay_order_id", "=", False)]), manual)
        self.assertEqual(sales.search([*mine, ("relay_order_id", "not in", order.ids)]), manual)

    def test_ten_notifications_and_a_late_replay(self):
        self.shop.add(100, [(501, 0, 2, "12.50")])
        first = self.notify(100, "original", b"payload")
        self.drain()
        self.assertEqual(self.stock(), (10, 2, 8))
        repeat = self.notify(100, "original", b"payload")
        self.assertEqual((repeat.outcome, repeat.duplicate_of_id), ("duplicate", first))
        for number in range(8):
            self.notify(100, f"new-{number}", b"payload")
        self.drain()
        order = self.binding(100)
        self.assertEqual(self.env["relay.event"].search_count([("external_id", "=", "100")]), 10)
        self.assertEqual((len(self.sales()), len(order.sale_order_id.picking_ids)), (1, 1))
        self.assertEqual(self.stock(), (10, 2, 8))
        self.deliver(order)
        self.drain("relay.outbound")
        self.assertEqual((order.state, self.stock()), ("completed", (8, 0, 8)))
        self.notify(100, "late", b"payload")
        self.drain()
        self.assertEqual((len(self.sales()), len(order.sale_order_id.picking_ids)), (1, 1))
        self.assertEqual((order.state, order.issue_code, self.stock()), ("completed", False, (8, 0, 8)))

    def test_many_notifications_need_one_store_read(self):
        self.shop.add(100, [(501, 0, 2, "12.50")])
        for _ in range(10):
            self.notify(100)
        self.drain()
        self.assertEqual(self.shop.calls["GET"], 1)
        outcomes = self.env["relay.event"].search([("external_id", "=", "100")]).mapped("outcome")
        self.assertEqual(sorted(outcomes), ["imported"] + ["no_change"] * 9)

    def test_forged_delivery_id_cannot_hide_a_message(self):
        self.shop.add(100, [(501, 0, 2, "12.50")])
        self.notify(100, "same-id", b"one")
        self.assertFalse(self.notify(100, "same-id", b"two").duplicate_of_id)

    def test_variation_maps_to_its_own_product(self):
        navy = self.make_product(self.env, self.main, "Planner navy", 600, variation=601, stock=5)
        self.make_product(self.env, self.main, "Planner sand", 600, variation=602, stock=5)
        order = self.import_order(lines=[(600, 601, 1, "24.00")])
        self.assertEqual(order.sale_order_id.order_line.product_id, navy)
        unknown = self.import_order(101, lines=[(600, 0, 1, "24.00")])
        self.assertEqual(unknown.issue_code, "product_unmapped", "the parent product is not a variation")

    def test_unsupported_orders_wait_for_review_untouched(self):
        fee = [{"id": 1, "name": "Gift wrap", "total": "2.00"}]
        cases = {
            "amounts_unsupported": [
                {"shipping_total": "4.00", "total": "29.00"}, {"total_tax": "2.00", "total": "27.00"},
                {"discount_total": "5.00", "total": "20.00"}, {"fee_lines": fee, "total": "27.00"},
                {"coupon_lines": [{"id": 1, "code": "x"}]}, {"refunds": [{"id": 1, "total": "-1.00"}]}],
            "currency_unsupported": [{"currency": "EUR"}],
            "total_mismatch": [{"total": "24.99"}],
            "customer_unmapped": [{"customer_id": 0}],
            "source_invalid": [{"line_items": None}, {"date_modified_gmt": "yesterday"}],
        }
        number = 200
        for code, changes in cases.items():
            for change in changes:
                number += 1
                with self.subTest(code=code, change=change):
                    order = self.import_order(number, **change)
                    self.assertEqual(order.issue_code, code, order.issue_detail)
                    self.assertTrue(order.next_action and order.issue_detail and order.issue_since)
                    self.assertFalse(order.sale_order_id)
        self.assertFalse(self.sales())
        self.assertEqual(self.stock(), (10, 0, 10))

    def test_quantity_and_price_must_be_exact(self):
        self.assertEqual(self.import_order(1, lines=[(501, 0, 1.5, "10.00")]).issue_code, "quantity_unsupported")
        self.assertEqual(self.import_order(2, lines=[(501, 0, 0, "10.00")]).issue_code, "quantity_unsupported")
        self.assertEqual(self.import_order(3, lines=[]).issue_code, "quantity_unsupported")
        third = {"id": 1, "product_id": 501, "variation_id": 0, "sku": "", "name": "", "quantity": 3,
                 "subtotal": "10.00", "total": "10.00", "total_tax": "0.00"}
        self.assertEqual(self.import_order(4, line_items=[third], total="10.00").issue_code, "total_mismatch")
        self.assertFalse(self.sales())

    def test_only_processing_orders_are_imported(self):
        for number, status in enumerate(["pending", "on-hold", "checkout-draft"], 1):
            order = self.import_order(number, status=status)
            self.assertEqual((order.state, order.issue_code), ("new", False))
        for number, status in enumerate(["cancelled", "failed", "refunded"], 11):
            order = self.import_order(number, status=status)
            self.assertEqual((order.state, order.issue_code), ("closed", False))
        self.assertFalse(self.sales())
        self.shop.change(1, status="processing")
        self.notify(1)
        self.drain()
        self.assertEqual(self.binding(1).state, "open")

    def test_missing_store_order(self):
        self.notify(999)
        self.drain()
        self.assertEqual(self.binding(999).issue_code, "source_missing")

    def test_shortage_is_held(self):
        order = self.import_order(lines=[(501, 0, 11, "12.50")])
        self.assertEqual((order.issue_code, order.sale_order_id.id), ("insufficient_stock", False))
        self.assertIn("11 needed, 10 free", order.issue_detail)

    def test_shortage_split_over_two_lines_is_held(self):
        order = self.import_order(lines=[(501, 0, 6, "12.50"), (501, 0, 6, "12.50")])
        self.assertEqual(order.issue_code, "insufficient_stock")

    def test_backorder_policy_shows_the_shortfall_and_never_completes(self):
        self.store.shortfall_policy = "backorder"
        order = self.import_order(lines=[(501, 0, 12, "12.50")])
        self.assertEqual((order.state, self.stock()), ("open", (10, 10, 0)))
        line = self.as_user(order, self.operator).get_detail()["lines"][0]
        self.assertEqual((line["quantity"], line["reserved"], line["delivered"]), (12, 10, 0))
        self.drain("relay.outbound")
        self.assertEqual(self.shop.orders[100]["status"], "processing")

    def test_refusal_by_odoo_leaves_nothing_behind(self):
        with self.patched_confirm():
            order = self.import_order()
        self.assertEqual((order.issue_code, order.issue_detail), ("odoo_refused", "Partner is blocked"))
        self.assertFalse(self.sales())
        self.assertEqual(self.stock(), (10, 0, 10))

    def patched_confirm(self):
        def refuse(_sale):
            raise UserError("Partner is blocked")
        return self.patch_method("sale.order", "action_confirm", refuse)

    def patch_method(self, model, name, function):
        from unittest.mock import patch
        return patch.object(self.env.registry[model], name, function)

    # -- After the import -----------------------------------------------------------------------
    def test_later_changes_are_reported_not_applied(self):
        order = self.import_order()
        self.shop.set_quantity(100, 0, 3)
        self.notify(100)
        self.drain()
        self.assertEqual(order.issue_code, "source_changed")
        self.assertEqual(order.sale_order_id.order_line.product_uom_qty, 2)

        still_wrong = self.as_user(order, self.operator).action_check()
        self.assertEqual(still_wrong["status"], "review", "asking again does not make it right")
        with Form(order.sale_order_id.with_user(self.operator)) as form, form.order_line.edit(0) as line:
            line.product_uom_qty = 3
        order.sale_order_id.order_line.price_unit = 12.5
        self.assertEqual(self.as_user(order, self.operator).action_check()["status"], "no_change")
        self.assertFalse(order.issue_code)

    def test_cancellation_after_import_is_never_applied_automatically(self):
        order = self.import_order()
        self.shop.change(100, status="cancelled")
        self.notify(100)
        self.drain()
        self.assertEqual((order.issue_code, order.sale_order_id.state), ("status_conflict", "sale"))
        self.assertEqual(self.stock(), (10, 2, 8))
        order.sale_order_id.with_user(self.operator)._action_cancel()
        self.as_user(order, self.operator).action_check()
        self.assertEqual((order.state, order.issue_code, self.stock()), ("closed", False, (10, 0, 10)))

    def test_changed_mapping_does_not_rewrite_an_imported_order(self):
        order = self.import_order()
        self.env["relay.product.map"].search([
            ("store_id", "=", self.store.id), ("external_product_id", "=", "501")]).product_id = self.pen
        self.notify(100)
        self.drain()
        self.assertEqual((order.line_ids.product_id, order.issue_code), (self.notebook, False))

    def test_older_store_answer_is_retried_not_applied(self):
        order = self.import_order()
        self.shop.change(100, status="on-hold", touch=False, date_modified_gmt="2025-01-01T00:00:00")
        event = self.notify(100)
        self.drain()
        self.assertEqual((order.source_status, order.issue_code), ("processing", False))
        self.assertEqual((event.state, event.attempts), ("pending", 1))
        self.assertIn("older version", event.last_error)

    def test_same_timestamp_with_new_content_is_noticed(self):
        order = self.import_order()
        stamp = self.shop.orders[100]["date_modified_gmt"]
        self.shop.set_quantity(100, 0, 5)
        self.shop.orders[100]["date_modified_gmt"] = stamp
        self.notify(100)
        self.drain()
        self.assertEqual(order.issue_code, "source_changed")

    # -- Delivery -------------------------------------------------------------------------------
    def test_partial_delivery_does_not_complete_the_store_order(self):
        order = self.import_order()
        self.deliver(order, quantity=1)
        self.drain("relay.outbound")
        self.assertEqual((order.state, order.issue_code, self.shop.calls["PUT"]), ("open", False, 0))
        self.assertEqual(self.stock(), (9, 1, 8))
        self.deliver(order)
        self.drain("relay.outbound")
        self.assertEqual((order.state, self.shop.orders[100]["status"]), ("completed", "completed"))
        self.assertEqual(self.stock(), (8, 0, 8))

    def test_partial_delivery_without_backorder_needs_a_person(self):
        order = self.import_order()
        self.deliver(order, quantity=1, backorder=False)
        self.drain("relay.outbound")
        self.assertEqual((order.issue_code, self.shop.calls["PUT"]), ("delivery_mismatch", 0))

    def test_cancelled_transfer_needs_a_person(self):
        order = self.import_order()
        order.sale_order_id.picking_ids.with_user(self.picker).action_cancel()
        self.env.invalidate_all()
        self.assertEqual(order.issue_code, "delivery_mismatch")
