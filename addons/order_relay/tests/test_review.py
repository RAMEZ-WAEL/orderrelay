from odoo.tests import tagged

from .common import RelayCase


@tagged("post_install", "-at_install", "order_relay")
class TestReview(RelayCase):
    """Problems of one order are independent: solving one never hides or withdraws another."""

    def check(self, order):
        return self.as_user(order, self.operator).action_check()

    def store_says(self, order, **values):
        """Something changes in the store, and its notification is processed."""
        self.shop.change(int(order.external_id), **values)
        self.notify(order.external_id)
        self.drain()

    def refund(self, order, amount="-12.50"):
        """WooCommerce keeps lines and total as they were and only adds the refund."""
        self.store_says(order, refunds=[{"id": 9000, "reason": "", "total": amount}])

    # -- Independence ---------------------------------------------------------------------------
    def test_store_conflict_does_not_hide_a_delivery_problem(self):
        order = self.import_order()
        self.deliver(order, quantity=1, backorder=False)
        self.store_says(order, status="on-hold")
        self.assertEqual(set(order.issue_ids.mapped("code")), {"status_conflict", "delivery_mismatch"})
        self.store_says(order, status="processing")
        self.assertEqual((order.state, order.issue_code), ("open", "delivery_mismatch"))

    def test_corrected_delivery_does_not_hide_a_store_conflict(self):
        order = self.import_order()
        self.deliver(order)
        self.drain("relay.outbound")
        self.store_says(order, status="on-hold")
        returned = self.return_goods(order, 2)
        self.assertEqual(set(order.issue_ids.mapped("code")), {"status_conflict", "delivery_mismatch"})
        self.return_goods(order, 2, picking=returned)  # the return itself is returned: delivered again
        self.assertEqual(order.issue_code, "status_conflict")

    def test_every_open_problem_is_shown_in_the_order_to_solve_them(self):
        self.shop.add(100, [(501, 0, 1, "12.50"), (502, 0, 1, "3.20")], customer=99)
        self.notify(100)
        self.drain()
        order = self.binding(100)
        detail = order.with_user(self.supervisor).get_detail()
        self.assertEqual([issue["code"] for issue in detail["issues"]], ["product_unmapped", "customer_unmapped"])
        self.assertTrue(detail["actions"]["map"])
        workspace = self.env["relay.order"].with_user(self.viewer).get_workspace(issue="customer_unmapped")
        self.assertEqual([card["id"] for card in workspace["orders"]], order.ids)
        self.assertEqual(workspace["review_count"], 1)
        self.assertEqual({i["code"]: i["count"] for i in workspace["issues"]}, {"product_unmapped": 1, "customer_unmapped": 1})

    def test_waiting_time_counts_from_the_oldest_open_problem(self):
        order = self.import_order()
        self.deliver(order, quantity=1, backorder=False)
        order.issue_ids.since = "2026-01-01 08:00:00"
        self.store_says(order, status="on-hold")
        self.assertEqual(str(order.issue_since), "2026-01-01 08:00:00")

    # -- What the screen is told ----------------------------------------------------------------
    def workspace(self, user=None, **options):
        return self.env["relay.order"].with_user(user or self.viewer).get_workspace(**options)

    def test_queue_tells_amount_severity_and_the_longest_wait(self):
        blocked = self.import_order(100, lines=[(502, 0, 1, "3.20")])
        conflict = self.import_order(101)
        self.store_says(conflict, status="on-hold")
        self.import_order(102)
        conflict.issue_ids.since = "2026-01-01 08:00:00"
        workspace = self.workspace()
        self.assertEqual(
            [(card["id"], card["total"], card["currency"], card["severity"]) for card in workspace["orders"]],
            [(conflict.id, 25.0, "USD", "conflict"), (blocked.id, 3.2, "USD", "blocked")])
        self.assertEqual(workspace["oldest"], {"id": conflict.id, "title": "#101", "since": "2026-01-01 08:00:00"})
        self.assertEqual(self.workspace(search="no-such-order")["oldest"]["id"], conflict.id, "the header ignores the search")

    def test_chosen_reason_stays_listed_after_its_last_order_was_solved(self):
        self.assertEqual(self.workspace(issue="missing")["issues"], [{"code": "missing", "label": "Missing in Odoo", "count": 0}])
        self.assertIsNone(self.workspace()["oldest"])

    def test_store_health(self):
        def card():
            return self.workspace()["stores"][0]

        def check():
            self.store.with_user(self.operator).action_check_now()
            self.drain("relay.scan")

        self.assertEqual((card()["scan"], card()["last_done_at"], card()["has_credentials"]), (None, False, True))
        self.shop.add(100, [(501, 0, 2, "12.50")])
        check()
        self.assertEqual((card()["scan"]["state"], card()["scan"]["flagged"]), ("done", self.binding(100).ids))
        finished = card()["last_done_at"]
        self.assertTrue(finished)
        self.store.max_attempts = 1
        self.shop.fail(503)
        check()
        self.assertEqual((card()["scan"]["state"], card()["last_done_at"]), ("failed", finished))
        self.assertIn("503", card()["scan"]["error"])
        self.store.sudo().api_key = False
        self.assertFalse(card()["has_credentials"])

    def test_each_mapping_leaves_only_the_problems_that_remain(self):
        order = self.import_order(lines=[(501, 0, 1, "12.50"), (502, 0, 1, "3.20")], customer=99)
        work = self.as_user(order, self.supervisor)
        result = work.action_map_product(order.line_ids[1].id, self.pen.id)
        self.assertEqual((result["status"], [i["code"] for i in result["detail"]["issues"]]), ("mapped", ["customer_unmapped"]))
        self.assertIn("Map the store customer", result["message"])
        result = work.action_map_customer(self.partner.id)
        self.assertEqual([i["code"] for i in result["detail"]["issues"]], ["missing"])
        self.assertFalse(self.sales(), "a mapping imports nothing by itself")

    def test_mapping_is_kept_when_the_store_does_not_answer(self):
        order = self.import_order(lines=[(502, 0, 1, "3.20")])
        self.shop.fail(503)
        result = self.as_user(order, self.supervisor).action_map_product(order.line_ids.id, self.pen.id)
        self.assertEqual((result["status"], order.line_ids.product_id, order.issue_code), ("mapped", self.pen, "product_unmapped"))
        self.assertIn("could not be read", result["message"])

    # -- Refunds and cancellations --------------------------------------------------------------
    def test_partial_refund_after_import_needs_a_person(self):
        order = self.import_order()
        self.refund(order)
        self.assertEqual(order.issue_code, "amounts_unsupported")
        self.assertIn("refund", order.issue_detail)
        self.deliver(order)
        self.drain("relay.outbound")
        self.assertEqual(self.shop.calls["PUT"], 0)

    def test_full_refund_and_cancelled_sale_agree(self):
        order = self.import_order()
        self.store_says(order, status="refunded", refunds=[{"id": 9000, "reason": "", "total": "-25.00"}])
        self.assertEqual(order.issue_code, "status_conflict")
        order.sale_order_id.with_user(self.operator)._action_cancel()
        self.check(order)
        self.assertEqual((order.state, order.issue_code, self.stock()), ("closed", False, (10, 0, 10)))

    def test_cancellation_never_hides_goods_that_left(self):
        order = self.import_order()
        self.deliver(order, quantity=1)
        self.store_says(order, status="cancelled")
        order.sale_order_id.with_user(self.operator)._action_cancel()
        self.check(order)
        self.assertNotEqual(order.state, "closed")
        self.assertIn("1 unit", order.issue_detail)

    def test_order_cancelled_everywhere_comes_back_when_the_store_reopens_it(self):
        order = self.import_order()
        order.sale_order_id.with_user(self.operator)._action_cancel()
        self.store_says(order, status="cancelled")
        self.assertEqual((order.state, order.issue_code), ("closed", False))
        self.store_says(order, status="processing")
        self.assertEqual((order.state, order.issue_code), ("open", "status_conflict"))

    def test_order_closed_by_a_person_comes_back_when_the_store_reopens_it(self):
        order = self.import_order()
        self.store_says(order, status="cancelled")
        self.as_user(order, self.supervisor).action_close("Customer was called")
        self.store_says(order, touch=True)
        self.assertEqual((order.state, order.issue_code), ("closed", False), "the same status is not news")
        self.store_says(order, status="processing")
        self.assertTrue(order.issue_code)

    # -- Notifications that had given up --------------------------------------------------------
    def test_successful_read_settles_notifications_that_had_given_up(self):
        self.store.max_attempts = 1
        self.shop.add(100, [(501, 0, 2, "12.50")])
        self.shop.fail(503)
        event = self.notify(100)
        self.drain()
        order = self.binding(100)
        self.assertEqual((event.state, order.issue_code), ("failed", "store_unreachable"))
        self.assertEqual(self.preview(order)["status"], "ready")
        self.assertEqual((event.state, order.issue_code), ("done", "missing"))

    def return_goods(self, order, quantity, picking=None):
        picking = picking or order.sale_order_id.picking_ids
        wizard = self.env["stock.return.picking"].with_context(
            active_id=picking.id, active_ids=picking.ids, active_model="stock.picking").create({})
        wizard.product_return_moves.quantity = quantity
        returned = self.env["stock.picking"].browse(wizard.action_create_returns()["res_id"])
        returned.move_ids.picked = True
        returned.with_user(self.picker).button_validate()
        self.env.invalidate_all()
        return returned
