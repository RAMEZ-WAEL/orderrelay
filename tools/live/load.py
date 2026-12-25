"""Live load: many real WooCommerce orders at once, through genuine notifications, delivery and the store update.

Usage: load.py ORDERS

Unlike `tools/orderrelay.py workload`, nothing here is simulated: WooCommerce creates the orders, its own scheduler sends the
notifications, and Odoo's scheduled worker reads every order over TLS. Repeats are re-sent copies of genuine deliveries.
"""
import random
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from common import captured_deliveries, deliver, expect, save_evidence, wait_for
from replay import Fixture

BATCH = 50  # orders per WooCommerce batch request


def seconds(earlier, later):
    return (datetime.fromisoformat(later) - datetime.fromisoformat(earlier)).total_seconds()


def summary(values):
    values = sorted(values)
    return {"median": values[len(values) // 2], "p95": values[int(len(values) * .95)], "max": values[-1]}


def main(count):
    rng = random.Random(count)
    quantities = [rng.randint(1, 4) for _ in range(count)]
    units, patience = sum(quantities), 120 + count * 6
    fixture = Fixture(units=units)
    operator, buyer = fixture.operator, fixture.store.buyer()
    started = time.monotonic()
    orders = []
    for first in range(0, count, BATCH):
        answer = fixture.store.call("POST", "/orders/batch", json={"create": [{
            "status": "processing", "customer_id": buyer,
            "line_items": [{"product_id": fixture.external_product[0], "quantity": quantity}],
        } for quantity in quantities[first:first + BATCH]]})
        orders += [str(order["id"]) for order in answer["create"]]
    created = time.monotonic() - started
    expect(len(set(orders)) == count, f"the store created {len(set(orders))} orders")
    print(f"  {created:6.1f} s  WooCommerce created {count} orders", flush=True)

    mine = ("external_id", "in", orders)

    def number(model, *domain):
        return operator(model, "search_count", [mine, *domain])

    wait_for("every order to be imported", lambda: number("relay.order", ("sale_order_id", "!=", False)) == count,
             timeout=patience, interval=1)
    imported = time.monotonic() - started
    print(f"  {imported:6.1f} s  all imported", flush=True)

    # Send a genuine notification again for every order, half of them exact copies, eight at a time.
    def repeat(order_id):
        original = captured_deliveries(order_id)[0]
        headers = dict(original["headers"])
        if int(order_id) % 2:
            headers["X-WC-Webhook-Delivery-ID"] = f"load-{order_id}"
        return deliver(original["body"].encode(), headers)[0]

    with ThreadPoolExecutor(8) as pool:
        refused = [code for code in pool.map(repeat, orders) if code != 200]
    expect(not refused, f"refused repeats: {refused}")
    wait_for("the repeats to be processed", lambda: not number("relay.event", ("state", "=", "pending")), timeout=patience, interval=1)
    repeated = time.monotonic() - started
    expect(fixture.measure() == (count, count, 0, units, units, 0), f"after the repeats: {fixture.measure()}")
    print(f"  {repeated:6.1f} s  {count} repeats processed, still {count} sales and {units} units reserved", flush=True)

    bindings = operator.search_read("relay.order", [mine], ["picking_ids"])
    delivering = time.monotonic()
    for binding in bindings:
        fixture.warehouse_user("stock.picking", "button_validate", binding["picking_ids"])
    delivered = time.monotonic() - delivering
    wait_for("every store order to be completed", lambda: number("relay.order", ("state", "=", "completed")) == count,
             timeout=patience, interval=1)
    completed = time.monotonic() - delivering
    print(f"  {time.monotonic() - started:6.1f} s  all delivered and completed in the store", flush=True)

    # The store announces every completion as well. Those echoes belong to the work.
    echo = ("claimed_status", "=", "completed")
    wait_for("the store's echoes", lambda: number("relay.event", echo) >= count and not number(
        "relay.event", ("state", "=", "pending")), timeout=patience, interval=1)
    settled = time.monotonic() - delivering
    events = operator.search_read("relay.event", [mine], ["received_at", "processed_at", "outcome", "attempts", "state"])
    statuses = Counter()
    for first in range(0, count, BATCH):  # few enough numbers to fit into an address
        for order in fixture.store.call("GET", "/orders", params={"include": ",".join(orders[first:first + BATCH]), "per_page": BATCH}):
            statuses[order["status"]] += 1
    result = {
        "orders": count, "units": units, "notifications": len(events), "outcomes": dict(Counter(e["outcome"] for e in events)),
        "failed_notifications": sum(e["state"] == "failed" for e in events),
        "retried_notifications": sum(e["attempts"] > 1 for e in events),
        "store_creation_seconds": round(created, 1), "imported_after_seconds": round(imported, 1),
        "orders_per_minute_created_to_imported": round(count / imported * 60, 1),
        "notification_wait_seconds": summary([
            seconds(e["received_at"], e["processed_at"]) for e in events if e["outcome"] == "imported"]),
        "delivery_seconds": round(delivered, 1), "completed_after_delivery_started_seconds": round(completed, 1),
        "orders_per_minute_delivered_to_completed": round(count / completed * 60, 1),
        "last_echo_after_delivery_started_seconds": round(settled, 1), "store_statuses": dict(statuses),
        "in_review": number("relay.order", ("issue_code", "!=", False)),
        "duplicate_sales": int(fixture.measure()[0]) - count,
    }
    expect(fixture.measure() == (count, 0, count, 0, 0, 0), f"final native records: {fixture.measure()}")
    expect(statuses == {"completed": count}, f"store statuses: {statuses}")
    expect(result["outcomes"].get("imported") == count and not result["in_review"], f"unexpected outcome: {result}")
    save_evidence(f"load_{count}", result)
    print(f"OK: {count} live orders, {result['orders_per_minute_created_to_imported']} imported per minute, no duplicate, no review")


if __name__ == "__main__":
    main(int(sys.argv[1]))
