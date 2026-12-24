"""Fulfillment seen from both sides (A07): what the warehouse and the store do to one order after its import.

Usage: fulfillment.py partial | cancelled | returned | independent | refunded

Each run has its own SKU with ten units. Quantities are native Odoo records; what reached the store comes from
the store's own journal.
"""
import sys

from common import captured_deliveries, expect, save_evidence, wait_for
from failures import another_run, first_failure, retry
from faults import armed, journal
from replay import COLUMNS, Fixture


def settled(fixture, genuine):
    """Wait until the store has sent this many notifications of its own and Odoo has processed them all."""
    wait_for(f"{genuine} genuine notifications", lambda: len(captured_deliveries(fixture.order_id)) >= genuine)
    return fixture.settled(genuine)


def imported(quantity):
    """A fixture whose order came in through the store's own webhook, with no notification left on its way."""
    fixture = Fixture()
    order = fixture.store.order([(fixture.external_product, quantity)])
    fixture.order_id = order["id"]
    events = settled(fixture, 2)  # the store announces a new order twice: created and updated
    genuine = {str(d["headers"]["X-WC-Webhook-Delivery-ID"]) for d in captured_deliveries(order["id"])}
    first = [e["delivery_id"] for e in events if e["outcome"] == "imported"]
    expect(len(first) == 1 and first[0] in genuine, f"not imported once by a genuine notification: {events}")
    print(f"Store order #{order['number']} for {quantity} x {fixture.sku}, imported by its own notification\n")
    print(f"  {'Point':<34}" + "".join(f"{c:>16}" for c in COLUMNS))
    return fixture


def transfers(fixture):
    return fixture.warehouse_user.search_read(
        "stock.picking", [("id", "in", fixture.binding()[0]["picking_ids"])], ["state", "move_ids", "backorder_id"], order="id")


def outbound(fixture):
    return fixture.operator.search_read(
        "relay.outbound", [("order_id.external_id", "=", str(fixture.order_id))], ["state", "attempts", "message"])


def check(fixture, point, numbers, **expected):
    """Compare the native numbers, both systems' view of the order and the integration's writes, all at once."""
    measured = fixture.measure()
    print(f"  {point:<34}" + "".join(f"{value:>16g}" for value in measured), flush=True)
    expect(measured == numbers, f"{point}: expected {numbers}, measured {measured}")
    bindings, order_id = fixture.binding(), fixture.order_id
    expect(len(bindings) == 1, f"{len(bindings)} bindings exist for one store order")
    expect(journal(order_id, "request", method="GET"), "the store journal is empty, so it cannot prove that nothing was written")
    actual = {
        "transfers": [t["state"] for t in transfers(fixture)],
        "relay": (bindings[0]["state"], bindings[0]["issue_code"]),
        "outbound": [o["state"] for o in outbound(fixture)],
        "store": fixture.store.call("GET", f"/orders/{order_id}")["status"],
        "writes": len(journal(order_id, "request", method="PUT")),
        "completions": len(journal(order_id, "status", to="completed")),
    }
    expect(actual == expected, f"{point}: expected {expected}, found {actual}")
    return {"point": point, **dict(zip(COLUMNS, measured, strict=True)), **actual}


def store_says(fixture, method="PUT", path="", **values):
    """Change the order in the store, and wait until Odoo has processed the store's own notification of it."""
    known = len(captured_deliveries(fixture.order_id))
    fixture.store.call(method, f"/orders/{fixture.order_id}{path}", json=values)
    return settled(fixture, known + 1)


def ship(fixture, quantity=None, backorder=True):
    """The warehouse user validates the open transfer; for a part of it, they also decide about a backorder."""
    user = fixture.warehouse_user
    [transfer] = [t for t in transfers(fixture) if t["state"] == "assigned"]
    if quantity is None:
        answer = user("stock.picking", "button_validate", [transfer["id"]])
    else:
        [move] = transfer["move_ids"]
        user("stock.picking", "write", [transfer["id"]], {"move_ids": [(1, move, {"quantity": quantity})]})
        question = user("stock.picking", "button_validate", [transfer["id"]])
        wizard = "stock.backorder.confirmation"
        expect(isinstance(question, dict) and question["res_model"] == wizard, f"Odoo did not offer a backorder: {question}")
        decision = "process" if backorder else "process_cancel_backorder"
        answer = user(wizard, decision, [user(wizard, "create", {}, context=question["context"])], context=question["context"])
    expect(answer is True, f"validation asked for more input: {answer}")


def partial():
    fixture = imported(3)
    untouched = {"store": "processing", "writes": 0, "completions": 0, "outbound": [], "relay": ("open", False)}
    rows = [check(fixture, "After the import", (1, 1, 0, 10, 3, 7), transfers=["assigned"], **untouched)]
    ship(fixture, 1)
    # The store update is queued in the validation transaction itself, so its absence needs no waiting.
    rows.append(check(fixture, "After 1 of 3 units is delivered", (1, 1, 1, 9, 2, 7), transfers=["done", "assigned"], **untouched))
    first, rest = transfers(fixture)
    expect(rest["backorder_id"] and rest["backorder_id"][0] == first["id"], "the open transfer is not a backorder of the first")
    ship(fixture)
    wait_for("the finished store update", lambda: [o["state"] for o in outbound(fixture)] == ["done"])
    settled(fixture, 3)  # the store also announces our own change; that must not start anything
    rows.append(check(
        fixture, "After the backorder is delivered", (1, 0, 2, 7, 0, 7), transfers=["done", "done"],
        store="completed", writes=1, completions=1, outbound=["done"], relay=("completed", False)))
    save_evidence("fulfillment_partial", {"sku": fixture.sku, "store_order": fixture.order_id, "table": rows})
    print(f"\nOrder {fixture.order_id}: 1 of 3 units left the store processing without a write; the backorder completed it with one")


def cancelled():
    fixture = imported(2)
    numbers = (1, 1, 0, 10, 2, 8)
    unwritten = {"writes": 0, "completions": 0}
    rows = [check(fixture, "After the import", numbers, transfers=["assigned"],
                  store="processing", outbound=[], relay=("open", False), **unwritten)]
    fixture.store.call("PUT", f"/orders/{fixture.order_id}", json={"status": "cancelled"})
    notice = settled(fixture, 3)[-1]
    expect(notice["outcome"] == "review", f"the cancellation was not sent to review: {notice}")
    rows.append(check(fixture, "After the store cancels", numbers, transfers=["assigned"],
                      store="cancelled", outbound=[], relay=("open", "status_conflict"), **unwritten))
    ship(fixture)
    wait_for("the store update to stop", lambda: [o["state"] for o in outbound(fixture)] == ["failed"])
    rows.append(check(fixture, "After it is shipped anyway", (1, 0, 1, 8, 0, 8), transfers=["done"],
                      store="cancelled", outbound=["failed"], relay=("delivered", "status_conflict"), **unwritten))
    expect(fixture.problems() == {"status_conflict", "outbound_failed"}, f"open problems: {fixture.problems()}")
    [stopped] = outbound(fixture)
    print(f"\nStore update stopped after {stopped['attempts']} attempt: {stopped['message']}")
    save_evidence("fulfillment_cancelled", {
        "sku": fixture.sku, "store_order": fixture.order_id, "table": rows, "store_update": stopped})
    print(f"Order {fixture.order_id}, cancelled in the store: reviewed, sale and stock untouched; "
          "shipped anyway, it stayed cancelled with 0 writes")


def bring_back(fixture):
    """The warehouse user takes everything back with Odoo's own return, and validates it."""
    user = fixture.warehouse_user
    [delivery] = [t for t in transfers(fixture) if t["state"] == "done"]
    wizard = user("stock.return.picking", "create", {"picking_id": delivery["id"]})
    back = user("stock.return.picking", "action_create_returns_all", [wizard])["res_id"]
    answer = user("stock.picking", "button_validate", [back])
    expect(answer is True, f"the return asked for more input: {answer}")


def returned():
    fixture = imported(2)
    untouched = {"store": "processing", "writes": 0, "completions": 0}
    # Two failed reads keep the update waiting for at least 45 seconds: time to bring the goods back.
    with armed(fixture.order_id, GET=["unavailable"] * 2):
        ship(fixture)
        first_failure(fixture)
        rows = [check(fixture, "Shipped, update still waiting", (1, 0, 1, 8, 0, 8), transfers=["done"],
                      outbound=["pending"], relay=("delivered", False), **untouched)]
        bring_back(fixture)
        rows.append(check(fixture, "Brought back before the update", (1, 0, 1, 10, 0, 10), transfers=["done", "done"],
                          outbound=["pending"], relay=("open", "delivery_mismatch"), **untouched))
        wait_for("the store update to stop", lambda: [o["state"] for o in outbound(fixture)] == ["failed"], timeout=300)
    another_run()
    rows.append(check(fixture, "After the update came due", (1, 0, 1, 10, 0, 10), transfers=["done", "done"],
                      outbound=["failed"], relay=("open", "delivery_mismatch"), **untouched))
    expect(fixture.problems() == {"delivery_mismatch"}, f"open problems: {fixture.problems()}")
    [stopped] = outbound(fixture)
    save_evidence("fulfillment_returned", {
        "sku": fixture.sku, "store_order": fixture.order_id, "table": rows, "store_update": stopped})
    print(f"\nOrder {fixture.order_id}: goods returned while the update waited; it stopped with 0 writes, the order is in review")


def independent():
    """Two problems at once, solved in both orders. Solving one must never take the other with it."""
    fixture, steps = imported(3), []

    def problems(point, *expected):
        found = fixture.problems()
        steps.append({"point": point, "problems": sorted(found)})
        print(f"  {point:<46}{', '.join(sorted(found)) or 'none'}", flush=True)
        expect(found == set(expected), f"{point}: expected {expected}")

    ship(fixture, 1, backorder=False)
    problems("1 of 3 delivered, no backorder", "delivery_mismatch")
    store_says(fixture, status="on-hold")
    problems("Put on hold in the store", "delivery_mismatch", "status_conflict")
    store_says(fixture, status="processing")
    problems("Released in the store", "delivery_mismatch")
    store_says(fixture, status="on-hold")
    problems("On hold again", "delivery_mismatch", "status_conflict")
    # The operator corrects the sale, which makes Odoo plan the missing two units again.
    [line] = fixture.operator.search_read(
        "sale.order.line", [("order_id", "=", fixture.binding()[0]["sale_order_id"][0])], ["product_uom_qty"])
    for quantity in (1, 3):
        fixture.operator("sale.order.line", "write", [line["id"]], {"product_uom_qty": quantity})
    ship(fixture)
    wait_for("the store update to stop", lambda: [o["state"] for o in outbound(fixture)] == ["failed"])
    problems("Rest delivered, store still on hold", "status_conflict", "outbound_failed")
    delivered = (1, 0, 2, 7, 0, 7)
    expect(fixture.measure() == delivered, f"native records: {fixture.measure()}")
    expect(not journal(fixture.order_id, "request", method="PUT"), "Odoo wrote to an order that is on hold")
    store_says(fixture, status="processing")
    problems("Released in the store", "outbound_failed")
    retry(fixture)
    wait_for("the finished store update", lambda: [o["state"] for o in outbound(fixture)] == ["done"])
    problems("Store update retried")
    row = check(fixture, "After the retry", delivered, transfers=["done", "done"], store="completed", writes=1,
                completions=1, outbound=["done"], relay=("completed", False))
    save_evidence("independent_problems", {"store_order": fixture.order_id, "steps": steps, "end": row})
    print(f"\nOrder {fixture.order_id}: delivery and store problems were solved in both orders; each stayed until it was solved itself")


def refunded():
    """One of two units is refunded with WooCommerce's own refund, after the import. Which goods go out is a person's call."""
    fixture = imported(2)
    [item] = fixture.store.call("GET", f"/orders/{fixture.order_id}")["line_items"]
    store_says(fixture, "POST", "/refunds", amount="12.50", api_refund=False,
               line_items=[{"id": item["id"], "quantity": 1, "refund_total": 12.5}])
    untouched = {"store": "processing", "writes": 0, "completions": 0}
    rows = [check(fixture, "After the refund", (1, 1, 0, 10, 2, 8), transfers=["assigned"], outbound=[],
                  relay=("open", "amounts_unsupported"), **untouched)]
    ship(fixture)
    wait_for("the store update to stop", lambda: [o["state"] for o in outbound(fixture)] == ["failed"])
    another_run()
    rows.append(check(fixture, "After both units are shipped anyway", (1, 0, 1, 8, 0, 8), transfers=["done"],
                      outbound=["failed"], relay=("delivered", "amounts_unsupported"), **untouched))
    expect(fixture.problems() == {"amounts_unsupported", "outbound_failed"}, f"open problems: {fixture.problems()}")
    save_evidence("fulfillment_refunded", {"sku": fixture.sku, "store_order": fixture.order_id, "table": rows})
    print(f"\nOrder {fixture.order_id}: a partial refund in the store went to review; shipped anyway, it was not completed, 0 writes")


if __name__ == "__main__":
    commands = {"partial": partial, "cancelled": cancelled, "returned": returned, "independent": independent, "refunded": refunded}
    commands[sys.argv[1]](*sys.argv[2:])
