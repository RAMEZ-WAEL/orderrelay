from datetime import timedelta

from freezegun import freeze_time
from odoo import fields
from odoo.tests import tagged

from .common import RelayCase


@tagged("post_install", "-at_install", "order_relay")
@freeze_time("2026-01-05 12:00:00")
class TestReconcile(RelayCase):
    """A05 and A09: finding what notifications missed, page by page, without importing anything."""

    def check(self, user=None):
        result = self.store.with_user(user or self.operator).with_context(
            allowed_company_ids=self.company.ids).action_check_now()
        self.drain("relay.scan")
        return self.env["relay.scan"].browse(result["scan_id"])

    def small(self, count, start=1, at=None):
        self.make_stock(count * 2)
        for number in range(start, start + count):
            self.shop.add(number, [(501, 0, 1, "12.50")], at=at)

    def make_stock(self, quantity):
        self.env["stock.quant"]._update_available_quantity(self.notebook, self.warehouse.lot_stock_id, quantity)

    def flagged(self):
        return sorted(int(i) for i in self.env["relay.order"].search([("issue_code", "=", "missing")]).mapped("external_id"))

    def test_missed_order_is_found_previewed_and_recovered_once(self):
        self.shop.add(100, [(501, 0, 2, "12.50")])
        scan = self.check()
        order = self.binding(100)
        self.assertEqual((scan.state, scan.seen_count, scan.flagged_order_ids), ("done", 1, order))
        self.assertEqual((order.issue_code, len(self.sales()), self.stock()), ("missing", 0, (10, 0, 10)))
        preview = self.preview(order)
        self.assertIsNone(preview["detail"]["sale"], "the screen decides its columns on this")
        self.assertEqual((len(self.sales()), self.stock()), (0, (10, 0, 10)))
        self.assertEqual(self.approve(order, preview)["status"], "imported")
        self.assertEqual(self.approve(order, preview)["status"], "no_change")
        self.check()
        self.assertEqual((len(self.sales()), order.issue_code, self.stock()), (1, False, (10, 2, 8)))

    def test_pages_with_equal_timestamps(self):
        self.store.scan_page_size = 3
        same = self.shop.tick()
        self.small(8, at=same)
        self.small(3, start=9)
        scan = self.check()
        self.assertEqual((scan.state, scan.seen_count, self.flagged()), ("done", 11, list(range(1, 12))))

    def test_interruption_on_a_later_page_resumes_there(self):
        self.store.scan_page_size = 2
        self.small(7)
        listing = {"count": 0}

        def interrupt(url_calls=listing):
            url_calls["count"] += 1
            return url_calls["count"] == 3

        original = self.shop._list

        def flaky(params):
            if interrupt():
                raise ConnectionResetError("worker killed")
            return original(params)

        self.shop._list = flaky
        scan = self.check()
        self.assertEqual((scan.state, scan.pages, scan.seen_count), ("pending", 2, 4))
        self.assertFalse(self.env["relay.scan"]._checkpoint(self.store), "an unfinished check moves no checkpoint")
        self.make_due("relay.scan")
        self.drain("relay.scan")
        self.assertEqual((scan.state, scan.seen_count, self.flagged()), ("done", 7, list(range(1, 8))))
        self.assertEqual(self.env["relay.order"].search_count([]), 7)

    def test_order_edited_during_the_scan_does_not_hide_others(self):
        self.store.scan_page_size = 2
        self.small(6)
        original, edited = self.shop._list, []

        def editing(params):
            page = original(params)
            if not edited:
                edited.append(1)
                self.shop.orders[1]["date_modified_gmt"] = "2026-01-05T12:30:00"  # leaves the window
            return page

        self.shop._list = editing
        self.check()
        self.assertEqual(self.flagged(), [1, 2, 3, 4, 5, 6])

    def test_checkpoint_overlap_and_failed_scan(self):
        self.small(1)
        first = self.check()
        self.assertEqual(first.window_start, fields.Datetime.now() - timedelta(days=7))
        self.store.max_attempts = 1
        self.shop.fail(503)
        failed = self.check()
        self.assertEqual((failed.state, failed.attempts), ("failed", 1))
        self.assertIn("HTTP 503", failed.last_error)
        third = self.check()
        self.assertEqual(third.window_start, first.window_end - timedelta(minutes=self.store.scan_overlap_minutes))

    def test_one_running_check_per_store(self):
        self.shop.fail(503)
        first = self.check()
        self.assertEqual((first.state, self.check()), ("pending", first))

    def test_agreement_costs_no_extra_reads(self):
        for number in range(1, 5):
            self.import_order(number, lines=[(501, 0, 1, "12.50")])
        reads = self.shop.calls["GET"]
        scan = self.check()
        self.assertEqual((scan.seen_count, len(scan.flagged_order_ids)), (4, 0))
        self.assertEqual(self.shop.calls["GET"] - reads, 1, "one listing, no single-order reads")

    def test_scan_reports_unmapped_and_stale_orders(self):
        self.shop.add(1, [(502, 0, 1, "3.20")])
        changed = self.import_order(2)
        self.shop.set_quantity(2, 0, 4)
        self.check()
        self.assertEqual(self.binding(1).issue_code, "product_unmapped")
        self.assertEqual(changed.issue_code, "source_changed")

    def test_history_from_before_the_connection_is_not_reported(self):
        self.shop.add(1, [(501, 0, 1, "12.50")], status="completed")
        self.assertGreater(self.store.create_date, self.shop.clock)
        self.check()
        self.assertEqual((self.binding(1).state, self.binding(1).issue_code), ("closed", False))

    def test_scheduled_checks_respect_the_interval(self):
        Scan = self.env["relay.scan"].sudo()
        Scan._schedule()
        Scan._schedule()
        mine = [("store_id", "=", self.store.id)]
        self.assertEqual(Scan.search_count(mine), 1)
        # create_date is written by PostgreSQL, so age the check instead of moving the frozen clock.
        self.env.cr.execute("UPDATE relay_scan SET create_date = %s WHERE store_id = %s", ["2026-01-05 11:29:00", self.store.id])
        self.env.invalidate_all()
        Scan._schedule()
        self.assertEqual(Scan.search_count(mine), 2)
