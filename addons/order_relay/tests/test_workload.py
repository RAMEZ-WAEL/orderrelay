import logging
import random
import time

from odoo.tests import tagged

from .common import RelayCase

_logger = logging.getLogger(__name__)


@tagged("post_install", "-at_install", "order_relay")
class TestWorkload(RelayCase):
    def test_mixed_workload_against_an_independent_expectation(self):
        """200 orders, 1,000 notifications in shuffled order, against the in-memory store.

        This measures the Odoo side only. It says nothing about WooCommerce throughput.
        """
        rng = random.Random(20260105)
        self.env["stock.quant"]._update_available_quantity(self.notebook, self.warehouse.lot_stock_id, 5000)
        expected = {number: rng.randint(1, 4) for number in range(1, 201)}
        for number, quantity in expected.items():
            self.shop.add(number, [(501, 0, quantity, "12.50")])
        stream = [(n, f"{n}-0") for n in expected]
        stream += [(n, f"{n}-{rng.randint(0, 3)}") for n in rng.choices(list(expected), k=800)]
        rng.shuffle(stream)
        unique = len(set(stream))
        started = time.monotonic()
        for index, (number, delivery) in enumerate(stream):
            self.notify(number, delivery, b"%d" % number)
            if index % 250 == 249:
                self.drain()
        self.drain()
        elapsed = time.monotonic() - started

        sales = self.sales()
        events = self.env["relay.event"].search([("store_id", "=", self.store.id)])
        actual = {int(o.external_id): sum(o.sale_order_id.order_line.mapped("product_uom_qty")) for o in
                  self.env["relay.order"].search([("store_id", "=", self.store.id)])}
        self.assertEqual(actual, expected)
        self.assertEqual(len(sales), len(expected))
        self.assertEqual(sum(sales.mapped("amount_total")), sum(expected.values()) * 12.5)
        self.assertEqual(self.stock()[1], sum(expected.values()))
        self.assertEqual(len(events), len(stream))
        self.assertEqual(len(events.filtered("duplicate_of_id")), len(stream) - unique)
        self.assertEqual(set(events.mapped("state")), {"done"})
        _logger.info(
            "WORKLOAD orders=%s notifications=%s exact_repeats=%s errors=0 seconds=%.1f",
            len(expected), len(stream), len(stream) - unique, elapsed)
