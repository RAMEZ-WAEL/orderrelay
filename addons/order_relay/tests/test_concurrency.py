import sys
import threading
import traceback
import uuid
from unittest.mock import patch

import psycopg2.errors
from odoo import SUPERUSER_ID, api
from odoo.modules.registry import DummyRLock, Registry
from odoo.tests import BaseCase, get_db_name, tagged

from ..services import transactions, woo_client
from .common import RelayFixture
from .fake_store import FakeStore


@tagged("post_install", "-at_install", "order_relay")
class TestConcurrency(RelayFixture, BaseCase):
    """A04: two real PostgreSQL transactions race for the same new order.

    These tests commit, because a race cannot be observed inside one rolled-back transaction. They run
    only against the disposable test database.
    """

    def setUp(self):
        super().setUp()
        self.db = Registry(get_db_name())
        # The test runner's thread owns the registry lock; other threads need the stand-in Odoo's own test
        # mode uses. Cursors and transactions stay real.
        lock = patch.object(Registry, "_lock", DummyRLock())
        lock.start()
        self.addCleanup(lock.stop)
        self.shop = FakeStore()
        patcher = patch.object(woo_client.requests, "Session", side_effect=lambda: self.shop)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tag = "r" + uuid.uuid4().hex[:6]
        with self.db.cursor() as cr:
            setup = self.make_setup(api.Environment(cr, SUPERUSER_ID, {}), self.tag)
            self.store_id, self.product_id, self.company_id = setup.store.id, setup.notebook.id, setup.company.id

    def env(self, cr):
        return api.Environment(cr, SUPERUSER_ID, {})

    def race(self, *contenders):
        """Release all contenders at once and hold each after its store read until all have started."""
        start, errors = threading.Barrier(len(contenders)), []

        def run(work):
            try:
                with self.db.cursor() as cr:
                    env = self.env(cr)
                    env.cr.execute("SELECT 1")
                    start.wait(10)
                    work(env)
            except Exception as error:  # noqa: BLE001 - reported by the assertion below
                errors.append(repr(error))

        threads = [threading.Thread(target=run, args=(work,)) for work in contenders]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(12)
        frames = sys._current_frames()
        errors += [
            "still running: " + "".join(traceback.format_stack(frames[t.ident])[-6:]) for t in threads if t.is_alive()]
        self.assertFalse(errors, "no contender may fail silently or loudly")

    def result(self):
        with self.db.cursor() as cr:
            env = self.env(cr)
            orders = env["relay.order"].search([("store_id", "=", self.store_id)])
            sales = env["sale.order"].search([("company_id", "=", self.company_id)])
            quants = env["stock.quant"].search([
                ("product_id", "=", self.product_id), ("location_id.usage", "=", "internal")])
            events = env["relay.event"].search([("store_id", "=", self.store_id)])
            return {
                "bindings": len(orders), "sales": len(sales), "transfers": len(sales.picking_ids),
                "reserved": sum(quants.mapped("reserved_quantity")), "issues": orders.filtered("issue_code").ids,
                "linked": orders.sale_order_id == sales, "events": sorted(events.mapped(lambda e: (e.state, e.outcome)))}

    def notify(self, *deliveries):
        with self.db.cursor() as cr:
            store = self.env(cr)["relay.store"].browse(self.store_id)
            for delivery in deliveries:
                store._as_engine().env["relay.event"]._receive(
                    store, topic="order.created", delivery_id=delivery, body=b"x", external_id="100", claimed_status="processing")

    def test_webhook_and_recovery_race_for_an_unbound_order(self):
        self.shop.add(100, [(501, 0, 2, "12.50")])
        self.notify("hook")
        outcomes, lost_races = {}, []
        meet = threading.Barrier(2)
        original_sleep = transactions.time.sleep

        def webhook(env):
            env["relay.event"]._drain()

        def recovery(env):
            engine = env["relay.store"].browse(self.store_id)._as_engine().env

            def work(inner, attempt):
                return inner["relay.order"]._synchronize(inner["relay.store"].browse(self.store_id), "100", "webhook")
            outcomes["recovery"] = transactions.in_new_transaction(engine, work)[0]

        # Both transactions take their snapshot before either inserts: the unbound order is really contested.
        insert = self.db["relay.order"]._lock_or_create

        def synchronized(records, store, external_id):
            records.env.cr.execute("SELECT count(*) FROM relay_order")
            if not meet.broken and meet.n_waiting < 2 and not lost_races:
                try:
                    meet.wait(5)
                except threading.BrokenBarrierError:
                    pass
            return insert(records, store, external_id)

        def counting_sleep(seconds):
            lost_races.append(seconds)
            original_sleep(seconds)

        with patch.object(self.db["relay.order"], "_lock_or_create", synchronized), \
                patch.object(transactions.time, "sleep", counting_sleep):
            self.race(webhook, recovery)

        result = self.result()
        self.assertEqual(
            {k: result[k] for k in ("bindings", "sales", "transfers", "reserved", "issues", "linked")},
            {"bindings": 1, "sales": 1, "transfers": 1, "reserved": 2, "issues": [], "linked": True})
        self.assertEqual(sorted([outcomes["recovery"], result["events"][0][1]]), ["imported", "no_change"])
        self.assertEqual(result["events"][0][0], "done")
        self.assertTrue(lost_races, "PostgreSQL must have aborted one contender, which then retried")

    def test_parallel_workers_share_the_queue(self):
        for number in range(1, 5):
            self.shop.add(number, [(501, 0, 1, "12.50")])
        with self.db.cursor() as cr:
            store = self.env(cr)["relay.store"].browse(self.store_id)
            for number in range(1, 5):
                for copy in range(3):
                    store._as_engine().env["relay.event"]._receive(
                        store, topic="order.updated", delivery_id=f"{number}-{copy}", body=b"x",
                        external_id=str(number), claimed_status="processing")
        self.race(*[lambda env: env["relay.event"]._drain()] * 3)
        result = self.result()
        self.assertEqual((result["bindings"], result["sales"], result["reserved"]), (4, 4, 4))
        self.assertEqual([state for state, _ in result["events"]], ["done"] * 12)

    def test_crash_before_commit_leaves_no_orphan(self):
        self.shop.add(100, [(501, 0, 2, "12.50")])
        self.notify("hook")
        with self.db.cursor() as cr:
            self.assertTrue(self.env(cr)["relay.event"]._claim())
        cr = self.db.cursor()  # the worker imports, then its connection dies before COMMIT
        store = self.env(cr)["relay.store"].browse(self.store_id)
        outcome = store._as_engine().env["relay.order"]._synchronize(store, "100", "webhook")
        self.assertEqual(outcome[0], "imported")
        cr.rollback()
        cr.close()
        self.assertEqual((self.result()["bindings"], self.result()["sales"], self.result()["reserved"]), (0, 0, 0))
        with self.db.cursor() as cr:  # the lease ends
            self.env(cr)["relay.event"].search([("store_id", "=", self.store_id)]).next_attempt_at = "2020-01-01"
        with self.db.cursor() as cr:
            self.env(cr)["relay.event"]._drain()
        result = self.result()
        self.assertEqual((result["bindings"], result["sales"], result["events"]), (1, 1, [("done", "imported")]))

    def test_two_warehouse_users_never_decide_on_the_same_old_picture(self):
        """The second of two deliveries must see the first, or both would call the order incomplete."""
        self.shop.add(100, [(501, 0, 2, "12.50")])
        self.notify("hook")
        with self.db.cursor() as cr:
            self.env(cr)["relay.event"]._drain()
        with self.db.cursor() as first, self.db.cursor() as second:
            orders = [self.env(cr)["relay.order"].search([("store_id", "=", self.store_id)]) for cr in (first, second)]
            orders[0]._lock()  # decides without writing anything
            first.commit()
            try:
                orders[1]._lock()
                self.fail("the second transaction went on with its old picture")
            except psycopg2.errors.SerializationFailure:  # Odoo repeats the whole request
                second.rollback()
