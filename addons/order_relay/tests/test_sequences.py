from datetime import datetime, timedelta
from unittest.mock import patch

from odoo.tests import tagged

from ..models import relay_scan
from .common import RelayCase


@tagged("post_install", "-at_install", "order_relay")
class TestSequences(RelayCase):
    """Several ordinary events in an unlucky order. Each test is a story that once ended wrong."""

    def news(self, order_id=100, **values):
        """The store changes and announces it."""
        self.shop.change(order_id, **values)
        self.notify(order_id)
        self.drain()

    def check(self, order):
        return self.as_user(order, self.operator).action_check()

    def close(self, order, reason="Handled by phone"):
        return self.as_user(order, self.supervisor).action_close(reason)

    def codes(self, order):
        return set(order.issue_ids.mapped("code"))

    # -- A person closed the order --------------------------------------------------------------
    def closed_and_importable(self):
        """Closed by a supervisor for a missing mapping, which somebody added later."""
        order = self.import_order(lines=[(501, 0, 1, "12.50"), (502, 0, 1, "3.20")])
        self.close(order)
        self.env["relay.product.map"].create({
            "store_id": self.store.id, "external_product_id": "502", "external_variation_id": "0", "product_id": self.pen.id})
        return order

    def test_closed_order_is_never_imported_without_a_person(self):
        order = self.closed_and_importable()
        self.shop.set_quantity(100, 1, 2)
        for _ in range(3):
            self.news()
            self.assertEqual((order.state, self.codes(order), len(self.sales())), ("new", {"missing"}, 0))
        self.assertIn(self.supervisor.name, order.issue_detail)
        self.assertEqual(self.approve(order, self.preview(order))["status"], "imported")
        self.assertFalse(order.closed_by_id)

    def test_store_outage_does_not_undo_the_closing_of_an_order(self):
        order = self.closed_and_importable()
        self.store.max_attempts = 1
        self.shop.fail(503)
        self.news()
        self.assertEqual(self.codes(order), {"store_unreachable"})
        self.news()
        self.assertFalse(self.sales(), "a person said that this order needs no import")

    def test_order_can_be_closed_while_the_store_is_gone(self):
        order = self.import_order(lines=[(502, 0, 1, "3.20")])
        self.shop.fail(503)
        self.assertEqual(self.close(order, "Shop retired")["status"], "closed")
        self.assertEqual((order.state, self.codes(order)), ("closed", set()))

    # -- The store order and the sale move apart and together -----------------------------------
    def edit_sale(self, order, **values):
        order.sale_order_id.order_line.write(values)

    def test_store_order_reduced_to_what_was_delivered_is_completed(self):
        order = self.import_order(lines=[(501, 0, 3, "12.50")])
        self.deliver(order, quantity=2)
        self.shop.set_quantity(100, 0, 2)
        self.news()
        self.assertEqual(self.codes(order), {"source_changed"})
        self.edit_sale(order, product_uom_qty=2)
        self.edit_sale(order, price_unit=12.5)
        self.check(order)
        self.assertEqual((order.state, self.codes(order), order.outbound_ids.state), ("delivered", set(), "pending"))
        self.drain("relay.outbound")
        self.assertEqual((order.state, self.shop.orders[100]["status"]), ("completed", "completed"))

    def test_delivered_order_reopened_after_closing_can_still_finish(self):
        self.store.max_attempts = 1
        order = self.import_order()
        self.deliver(order)
        self.shop.fail(503)
        self.drain("relay.outbound")
        self.assertEqual(self.codes(order), {"outbound_failed"})
        self.close(order)
        self.news(status="completed", refunds=[{"id": 1, "reason": "", "total": "-1.00"}])
        self.assertIn("amounts_unsupported", self.codes(order))
        self.shop.change(100, refunds=[])
        self.check(order)
        self.assertEqual((order.state, self.codes(order)), ("delivered", set()))

    def test_store_going_back_does_not_hide_an_edited_sale(self):
        order = self.import_order()
        self.shop.set_quantity(100, 0, 3)
        self.news()
        self.edit_sale(order, product_uom_qty=3)
        self.shop.set_quantity(100, 0, 2)
        self.news()
        self.assertEqual(self.codes(order), {"source_changed"})
        self.edit_sale(order, product_uom_qty=2)
        self.edit_sale(order, price_unit=12.5)
        self.check(order)
        self.assertEqual((order.state, self.codes(order)), ("open", set()))

    def test_edited_price_never_completes_the_store_order(self):
        order = self.import_order()
        self.edit_sale(order, price_unit=10)
        self.deliver(order)
        self.drain("relay.outbound")
        self.assertEqual((self.codes(order), self.shop.calls["PUT"]), ({"outbound_failed"}, 0))
        self.assertIn(order.sale_order_id.name, order.issue_detail)
        self.edit_sale(order, price_unit=12.5)
        self.as_user(order, self.operator).action_retry_store_update()
        self.drain("relay.outbound")
        self.assertEqual((order.state, self.codes(order), self.shop.calls["PUT"]), ("completed", set(), 1))

    # -- The store order goes to somebody else ---------------------------------------------------
    def other_buyer(self, external_id="8"):
        partner = self.env["res.partner"].create({"name": "Other buyer", "company_id": self.company.id})
        self.env["relay.customer.map"].create({
            "store_id": self.store.id, "external_customer_id": external_id, "partner_id": partner.id})
        return partner

    def test_order_moved_to_another_customer_is_not_delivered_to_the_first(self):
        order, other = self.import_order(), self.other_buyer()
        for customer in (8, 99):  # one with a contact in Odoo, one without
            self.news(customer_id=customer)
            self.assertEqual(self.codes(order), {"source_changed"})
            self.assertIn(f"customer {customer}", order.issue_detail)
        self.news(customer_id=8)
        sale = order.sale_order_id
        sale._action_cancel()
        sale.action_draft()
        sale.partner_id = other
        sale.order_line.write({"price_unit": 12.5, "tax_ids": [(5, 0, 0)]})
        sale.action_confirm()
        self.check(order)
        self.assertEqual((order.state, self.codes(order)), ("open", set()))
        self.deliver(order)
        self.drain("relay.outbound")
        self.assertEqual((order.state, self.shop.orders[100]["status"]), ("completed", "completed"))

    def test_store_update_waits_while_the_customer_is_in_doubt(self):
        order = self.import_order()
        self.other_buyer()
        self.deliver(order)
        self.shop.change(100, customer_id=8)  # its notification was lost
        self.drain("relay.outbound")
        self.assertEqual((self.codes(order), self.shop.calls["PUT"]), ({"outbound_failed"}, 0))
        self.check(order)
        self.assertEqual(self.codes(order), {"outbound_failed", "source_changed"})

    def test_guest_who_opens_an_account_later_is_no_problem(self):
        """WooCommerce then moves the guest's earlier orders to the new account."""
        self.other_buyer("0")
        order = self.import_order(customer=0)
        self.news(customer_id=99)
        self.assertEqual((order.state, self.codes(order)), ("open", set()))
        self.deliver(order)
        self.drain("relay.outbound")
        self.assertEqual(order.state, "completed")

    def test_other_contact_of_the_same_company_is_no_problem(self):
        order = self.import_order()
        order.sale_order_id.partner_id = self.env["res.partner"].create({
            "name": "Buying department", "parent_id": self.partner.id, "company_id": self.company.id})
        order.sale_order_id.order_line.product_uom_qty = 3
        order.sale_order_id.order_line.price_unit = 12.5
        self.shop.set_quantity(100, 0, 3)
        self.news()
        self.assertEqual((order.state, self.codes(order)), ("open", set()))

    def test_sale_of_another_customer_is_not_linked(self):
        order, sale = self.order_with_lost_link()
        sale.partner_id = self.other_buyer()
        sale.order_line.price_unit = 12.5
        result = self.as_user(order, self.supervisor).action_link_sale()
        self.assertEqual((result["status"], order.sale_order_id.id, self.codes(order)), ("review", False, {"existing_sale"}))
        self.assertIn("customer", result["message"])

    # -- Warehouses that do not reserve by themselves ---------------------------------------------
    def test_order_is_reserved_whatever_the_warehouse_does_on_its_own(self):
        self.warehouse.out_type_id.write({"reservation_method": "by_date", "reservation_days_before": 0})
        self.notebook.sale_delay = 30
        first = self.import_order(lines=[(501, 0, 4, "12.50")])
        self.warehouse.out_type_id.reservation_method = "manual"
        second = self.import_order(101, lines=[(501, 0, 5, "12.50")])
        self.assertEqual([(o.state, o.sale_order_id.picking_ids.state) for o in (first, second)], [("open", "assigned")] * 2)
        self.assertEqual(self.stock(), (10, 9, 1))
        third = self.import_order(102)
        self.assertEqual((third.state, self.codes(third)), ("new", {"insufficient_stock"}))

    def test_corrected_transfer_stops_the_store_update_with_the_true_reason(self):
        order = self.import_order()
        picking = self.deliver(order)
        picking.sudo().move_ids.move_line_ids.quantity = 1
        self.env.invalidate_all()
        self.drain("relay.outbound")
        self.assertEqual((self.codes(order), self.shop.calls["PUT"]), ({"outbound_failed"}, 0))
        self.assertIn("1 of 2 units", order.issue_detail)

    # -- A sale without a link ------------------------------------------------------------------
    def order_with_lost_link(self):
        sale = self.env["sale.order"].create({
            "company_id": self.company.id, "warehouse_id": self.warehouse.id, "partner_id": self.partner.id,
            "client_order_ref": "MAIN-100",
            "order_line": [(0, 0, {"product_id": self.notebook.id, "product_uom_qty": 2, "price_unit": 12.5})]})
        sale.action_confirm()
        order = self.import_order()
        self.assertEqual(self.codes(order), {"existing_sale"})
        return order, sale

    def test_cancellation_does_not_hide_a_sale_that_is_still_live(self):
        order, sale = self.order_with_lost_link()
        for status in ("on-hold", "cancelled"):
            self.news(status=status)
            self.assertEqual((order.state, self.codes(order)), ("new", {"existing_sale"}))
        sale._action_cancel()
        self.news()
        self.assertEqual((order.state, self.codes(order)), ("closed", set()))

    def test_linking_a_sale_of_a_cancelled_order_says_so(self):
        order, sale = self.order_with_lost_link()
        self.shop.change(100, status="cancelled")  # its notification was lost
        result = self.as_user(order, self.supervisor).action_link_sale()
        self.assertEqual((order.sale_order_id, self.codes(order)), (sale, {"status_conflict"}))
        self.assertIn("cancelled", result["message"])

    # -- Checks and workers that never finish ---------------------------------------------------
    def three_recent_orders(self):
        self.shop.clock = datetime.now() - timedelta(hours=1)
        for number in (1, 2, 3):
            self.shop.add(number, [(501, 0, 1, "12.50")])

    def scan(self):
        self.store.with_user(self.operator).action_check_now()
        self.drain("relay.scan")
        return self.env["relay.scan"].search([("store_id", "=", self.store.id)], limit=1)

    def test_one_unreadable_order_does_not_stop_the_check(self):
        self.three_recent_orders()
        self.shop.broken = {2}
        scan = self.scan()
        self.assertEqual((scan.state, scan.attempts), ("pending", 1), "it may be temporary, so it is tried again")
        self.store.max_attempts = 2
        self.make_due("relay.scan")
        self.drain("relay.scan")
        self.assertEqual((scan.state, scan.seen_count), ("done", 3))
        self.assertEqual([self.codes(self.binding(n)) for n in (1, 2, 3)], [{"missing"}, {"store_unreachable"}, {"missing"}])
        self.shop.broken = set()
        self.assertEqual(self.preview(self.binding(2))["status"], "ready")

    def test_slow_page_is_saved_in_parts(self):
        self.three_recent_orders()
        with patch.object(relay_scan, "PAGE_BUDGET_SECONDS", 0):
            scan = self.scan()
        self.assertEqual((scan.state, scan.seen_count, len(scan.flagged_order_ids)), ("done", 3, 3))
        self.assertGreaterEqual(scan.pages, 3)

    def test_job_that_kills_its_worker_every_time_reaches_a_person(self):
        self.store.max_attempts = 2
        self.shop.add(100, [(501, 0, 2, "12.50")])
        event = self.notify(100)
        for _ in range(2):
            self.assertTrue(self.env["relay.event"].sudo()._claim())  # and then the worker dies
            self.make_due("relay.event")
        self.drain()
        order = self.binding(100)
        self.assertEqual((event.state, self.codes(order), self.shop.calls["GET"]), ("failed", {"internal_error"}, 0))

    # -- Warehouses with several steps ----------------------------------------------------------
    def test_goods_still_to_be_picked_are_open_work(self):
        self.warehouse.delivery_steps = "pick_ship"
        order = self.import_order()
        pick = order.sale_order_id.picking_ids.filtered(lambda p: p.state == "assigned")
        self.assertEqual(pick.picking_type_code, "internal")
        self.move(pick, 1)
        ship = order.sale_order_id.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
        self.move(ship, 1)
        self.assertEqual((sum(order.sale_order_id.order_line.mapped("qty_delivered")), self.codes(order)), (1, set()))
        for _ in range(2):
            self.move(order.sale_order_id.picking_ids.filtered(lambda p: p.state == "assigned"), 1)
        self.assertEqual((order.state, self.codes(order)), ("delivered", set()))

    def move(self, picking, quantity):
        picking = picking.with_user(self.picker)
        picking.move_ids.quantity = quantity
        picking.move_ids.picked = True
        picking.with_context(skip_backorder=True).button_validate()
        self.env.invalidate_all()
