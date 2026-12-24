from unittest.mock import patch

import requests
from odoo.tests import tagged

from ..services import woo_client
from .common import RelayCase


@tagged("post_install", "-at_install", "order_relay")
class TestOutbound(RelayCase):
    """A07 and A08: telling the store, exactly when it is true, without repeating or looping."""

    def delivered(self):
        order = self.import_order()
        self.deliver(order)
        self.assertEqual(order.state, "delivered")
        return order

    def update(self, order):
        self.drain("relay.outbound")
        return order.outbound_ids

    def retry(self, order):
        self.make_due("relay.outbound")
        return self.update(order)

    def test_intent_is_part_of_the_warehouse_transaction(self):
        order = self.import_order()
        with self.assertRaises(ZeroDivisionError), self.env.cr.savepoint():
            self.deliver(order)
            self.assertEqual(len(order.outbound_ids), 1)
            raise ZeroDivisionError
        self.env.invalidate_all()
        self.assertEqual((order.state, len(order.outbound_ids)), ("open", 0))

    def test_success_is_read_back(self):
        order = self.delivered()
        job = self.update(order)
        self.assertEqual((job.state, order.state, self.shop.orders[100]["status"]), ("done", "completed", "completed"))
        self.assertTrue(job.verified_at)
        self.assertEqual(self.shop.calls["PUT"], 1)

    def test_timeout_after_success_is_confirmed_not_repeated(self):
        order = self.delivered()
        self.shop.fail("after", method="PUT")
        job = self.update(order)
        self.assertEqual((job.state, order.state), ("pending", "delivered"), "the outcome is unknown at this point")
        self.assertEqual(self.shop.orders[100]["status"], "completed")
        job = self.retry(order)
        self.assertEqual((job.state, order.state, self.shop.calls["PUT"]), ("done", "completed", 1))
        self.assertIn("answer was lost", job.message)

    def test_echo_of_our_own_update_changes_nothing(self):
        order = self.delivered()
        self.update(order)
        echo = self.notify(100)
        self.drain()
        self.update(order)
        self.assertEqual((echo.outcome, order.state, order.issue_code), ("no_change", "completed", False))
        self.assertEqual((self.shop.calls["PUT"], len(order.sale_order_id.picking_ids)), (1, 1))

    def test_echo_that_overtakes_the_confirmation(self):
        order = self.delivered()
        self.shop.fail("after", method="PUT")
        self.update(order)
        self.notify(100)
        self.drain()
        self.assertEqual((order.state, order.issue_code), ("delivered", False))
        self.retry(order)
        self.assertEqual((order.state, self.shop.calls["PUT"]), ("completed", 1))

    def test_temporary_errors_back_off_then_succeed(self):
        order = self.delivered()
        self.shop.fail(503, requests.exceptions.ConnectionError("https://ck_test:cs_test@store.test"))
        job = self.update(order)
        first_due = job.next_attempt_at
        self.assertEqual((job.state, job.attempts), ("pending", 1))
        self.assertNotIn("cs_test", job.last_error)
        job = self.retry(order)
        self.assertEqual(job.attempts, 2)
        self.assertGreater(job.next_attempt_at, first_due)
        self.assertNotIn("cs_test", job.last_error)
        self.assertEqual(self.retry(order).state, "done")

    def test_unusable_answers_are_retried_and_oversized_ones_are_not_read(self):
        order = self.delivered()
        self.shop.fail(b"<html>Maintenance</html>", method="GET")
        job = self.update(order)
        self.assertEqual((job.state, self.shop.calls["PUT"]), ("pending", 0))
        self.assertIn("other than JSON", job.last_error)
        with patch.object(woo_client, "MAX_RESPONSE_BYTES", 10):
            self.assertIn("too large", self.retry(order).last_error)
        with patch.object(woo_client, "ANSWER_DEADLINE", -1):
            self.assertIn("No answer", self.retry(order).last_error)
        self.assertEqual(self.retry(order).state, "done")

    def test_retry_limit_ends_in_review_and_can_be_resumed(self):
        self.store.max_attempts = 3
        order = self.delivered()
        self.shop.fail(*[503] * 3)
        for _ in range(5):
            self.retry(order)
        self.assertEqual((order.outbound_ids.state, order.outbound_ids.attempts), ("failed", 3))
        self.assertEqual((order.state, order.issue_code), ("delivered", "outbound_failed"))
        self.as_user(order, self.operator).action_retry_store_update()
        self.update(order)
        self.assertEqual((order.state, order.issue_code, self.shop.calls["PUT"]), ("completed", False, 1))
        self.assertEqual(self.stock(), (8, 0, 8))

    def test_conflicts_are_left_to_a_person(self):
        for number, change in enumerate([{"status": "cancelled"}, {"status": "refunded"}, {"total": "20.00"}], 1):
            with self.subTest(change):
                order = self.import_order(number, lines=[(501, 0, 1, "12.50")])
                self.deliver(order)
                self.shop.change(number, **change)
                self.update(order)
                self.assertEqual(order.issue_code, "outbound_failed")
        self.assertEqual(self.shop.calls["PUT"], 0)

    def test_failed_update_stays_in_review_after_the_store_changes_back(self):
        for number, (status, writes) in enumerate({"processing": 1, "completed": 0}.items(), 1):
            with self.subTest(status):
                order = self.import_order(number, lines=[(501, 0, 1, "12.50")])
                self.shop.change(number, status="cancelled")
                self.deliver(order)
                self.assertEqual(self.update(order).state, "failed")
                self.as_user(order, self.operator).action_check()
                self.assertEqual(order.issue_code, "status_conflict")
                self.shop.change(number, status=status)
                self.notify(number)
                self.drain()
                self.assertEqual((order.state, order.issue_code), ("delivered", "outbound_failed"))
                before = self.shop.calls["PUT"]
                self.as_user(order, self.operator).action_retry_store_update()
                self.update(order)
                self.assertEqual((order.state, order.issue_code), ("completed", False))
                self.assertEqual(self.shop.calls["PUT"] - before, writes)

    def test_refused_update_is_not_repeated(self):
        order = self.delivered()
        self.shop.fail(400, method="PUT")
        self.assertEqual(self.update(order).state, "failed")
        self.assertEqual((order.issue_code, self.shop.calls["PUT"]), ("outbound_failed", 1))

    def test_worker_death_is_recovered_after_the_lease(self):
        order = self.delivered()
        store_id, ids = self.env["relay.outbound"]._claim()  # committed claim, then the process dies
        self.assertEqual((store_id, ids), (self.store.id, order.outbound_ids.ids))
        self.assertIsNone(self.env["relay.outbound"]._claim(), "leased work is not handed out twice")
        self.assertEqual(self.retry(order).state, "done")
        self.assertEqual(order.outbound_ids.attempts, 2)

    def test_goods_returned_before_the_update_stop_it(self):
        order = self.delivered()
        picking = order.sale_order_id.picking_ids
        wizard = self.env["stock.return.picking"].with_context(
            active_id=picking.id, active_ids=picking.ids, active_model="stock.picking").create({})
        wizard.product_return_moves.quantity = 2
        returned = self.env["stock.picking"].browse(wizard.action_create_returns()["res_id"])
        returned.move_ids.picked = True
        returned.button_validate()
        self.update(order)
        self.assertEqual((order.issue_code, self.shop.calls["PUT"]), ("delivery_mismatch", 0))
