"""Synthetic workload with real commits: intake, import, delivery and store update of PARAMS["orders"] orders.

Runs in `odoo shell` against a disposable database. The store is the in-memory one of the addon's tests, with a fixed
answer time, so the numbers describe Odoo, PostgreSQL and this addon. They say nothing about WooCommerce.

Started by `python3 tools/orderrelay.py workload`, which prints and saves the result.
"""
import json
import random
import resource
import time
from collections import Counter
from unittest.mock import patch

from odoo import sql_db
from odoo.addons.order_relay.services import woo_client
from odoo.addons.order_relay.services.transactions import in_new_transaction
from odoo.addons.order_relay.tests.common import RelayFixture
from odoo.addons.order_relay.tests.fake_store import FakeStore

ORDERS, NOTIFICATIONS_PER_ORDER = PARAMS["orders"], 5  # noqa: F821 - PARAMS is put in front of this program
ANSWER_SECONDS, FAILING = PARAMS["answer_ms"] / 1000, 0.02  # noqa: F821
OPENING_STOCK = 10  # put there by the test fixture, on top of what the orders need
rng = random.Random(ORDERS)  # noqa: S311 - a repeatable workload, not a secret


class SlowStore(FakeStore):
    """Answers after a fixed time. A share of the reads fails with HTTP 503, a share of the writes loses its answer."""

    injected, broken_since, recoveries = Counter(), {}, []

    def request(self, method, url, **options):
        time.sleep(ANSWER_SECONDS)
        self.failures.clear()
        if rng.random() < FAILING:
            kind = "answer lost after PUT" if method == "PUT" else "HTTP 503 on GET"
            self.injected[kind] += 1
            self.broken_since.setdefault(url, time.monotonic())
            self.fail("after" if method == "PUT" else 503)
        elif since := self.broken_since.pop(url, None):
            self.recoveries.append(time.monotonic() - since)
        return super().request(method, url, **options)


def timed(work):
    queries, started = sql_db.sql_counter, time.monotonic()
    result = work()
    return result, time.monotonic() - started, sql_db.sql_counter - queries


def drain(model):
    """Work like the scheduled action, until every retry is settled too."""
    deadline = time.monotonic() + 300 + 3 * ORDERS
    while time.monotonic() < deadline:
        env[model]._drain()  # noqa: F821 - env comes from odoo shell
        env.cr.rollback()  # noqa: F821
        if not env[model].search_count([("state", "=", "pending")]):  # noqa: F821
            return
        time.sleep(0.1)
    raise TimeoutError(f"{model} still has unfinished jobs")


shop = SlowStore()
setup = RelayFixture.make_setup(env, "load", company=env.ref("base.main_company"))  # noqa: F821
setup.store.write({"retry_base_seconds": 1})
setup.store.invalidate_recordset()
quantities = {number: rng.randint(1, 4) for number in range(1, ORDERS + 1)}
units = sum(quantities.values())
env["stock.quant"]._update_available_quantity(setup.notebook, setup.warehouse.lot_stock_id, units)  # noqa: F821
env.cr.commit()  # noqa: F821
for number, quantity in quantities.items():
    shop.add(number, [(501, 0, quantity, "12.50")])
# Every order is announced once. The other notifications are exact repeats or new deliveries for a random order.
stream = [(number, f"{number}-0") for number in quantities]
stream += [(number, f"{number}-{rng.randint(0, 3)}")
           for number in rng.choices(list(quantities), k=ORDERS * (NOTIFICATIONS_PER_ORDER - 1))]
rng.shuffle(stream)
engine = setup.store._as_engine()


def receive():
    for number, delivery in stream:
        in_new_transaction(engine.env, lambda e, _, number=number, delivery=delivery: e["relay.event"]._receive(
            e["relay.store"].browse(setup.store.id), topic="order.updated", delivery_id=delivery, body=b"%d" % number,
            external_id=str(number), claimed_status="processing"))


def deliver():
    for sale in env["relay.order"].search([("store_id", "=", setup.store.id)]).sale_order_id:  # noqa: F821
        sale.picking_ids.button_validate()
        env.cr.commit()  # noqa: F821


with patch.object(woo_client.requests, "Session", side_effect=lambda: shop):
    _, intake_seconds, intake_queries = timed(receive)
    env.cr.rollback()  # noqa: F821
    _, import_seconds, import_queries = timed(lambda: drain("relay.event"))
    reads = shop.calls["GET"]
    _, delivery_seconds, _ = timed(deliver)
    _, update_seconds, update_queries = timed(lambda: drain("relay.outbound"))

env.invalidate_all()  # noqa: F821
one = lambda query, *args: (env.cr.execute(query, args), env.cr.fetchone()[0])[1]  # noqa: E731, F821
company = setup.company.id
checks = {
    "one sale per order": one("SELECT count(*) FROM sale_order WHERE company_id = %s", company) == ORDERS,
    "no sale without a store order": one(
        "SELECT count(*) FROM sale_order s LEFT JOIN relay_order r ON r.sale_order_id = s.id "
        "WHERE s.company_id = %s AND r.id IS NULL", company) == 0,
    "units sold": one("SELECT sum(l.product_uom_qty) FROM sale_order_line l JOIN sale_order s ON s.id = l.order_id "
                      "WHERE s.company_id = %s", company) == units,
    "amount": float(one("SELECT sum(amount_total) FROM sale_order WHERE company_id = %s", company)) == units * 12.5,
    "stock shipped once": one("SELECT coalesce(sum(quantity), 0) FROM stock_quant WHERE location_id = %s AND product_id = %s",
                              setup.warehouse.lot_stock_id.id, setup.notebook.id) == OPENING_STOCK,
    "every notification recorded": one("SELECT count(*) FROM relay_event WHERE store_id = %s", setup.store.id) == len(stream),
    "no unfinished job": one("SELECT (SELECT count(*) FROM relay_event WHERE state <> 'done') + "
                             "(SELECT count(*) FROM relay_outbound WHERE state <> 'done')") == 0,
    "nothing in review": one("SELECT count(*) FROM relay_issue") == 0,
    "store completed once per order": shop.calls["PUT"] == ORDERS and all(
        order["status"] == "completed" for order in shop.orders.values()),
}
usage = resource.getrusage(resource.RUSAGE_SELF)
result = {
    "orders": ORDERS, "notifications": len(stream), "exact_repeats": len(stream) - len(set(stream)),
    "answer_ms": round(ANSWER_SECONDS * 1000), "injected_failures": dict(shop.injected),
    "intake_seconds": round(intake_seconds, 1), "intake_per_second": round(len(stream) / intake_seconds, 1),
    "import_seconds": round(import_seconds, 1), "import_per_second": round(ORDERS / import_seconds, 2),
    "import_ms_per_order": round(import_seconds / ORDERS * 1000), "import_queries_per_order": round(import_queries / ORDERS),
    "store_reads": reads,
    "delivery_seconds": round(delivery_seconds, 1),
    "update_seconds": round(update_seconds, 1), "update_per_second": round(ORDERS / update_seconds, 2),
    "update_queries_per_order": round(update_queries / ORDERS),
    "recovered": len(shop.recoveries), "slowest_recovery_seconds": round(max(shop.recoveries, default=0), 1),
    "duplicate_sales": one("SELECT count(*) FROM sale_order WHERE company_id = %s", company) - ORDERS,
    "peak_memory_mb": round(usage.ru_maxrss / 1024), "cpu_seconds": round(usage.ru_utime + usage.ru_stime, 1),
    "database_mb": round(one("SELECT pg_database_size(current_database())") / 2**20),
    "checks": checks, "passed": all(checks.values()),
}
print("RESULT " + json.dumps(result))
