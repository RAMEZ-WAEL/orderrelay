"""Break the real store, and the worker, while Odoo completes an order there (A08).

Usage: failures.py lost-answer | store-down | retry-limit | refused | dropped | unexpected-import | unexpected-update
       failures.py death-start | death-finish ORDER

The counts come from the store's own journal, so Odoo is not asked how often it wrote. The two death commands belong
together: tools/orderrelay.py kills Odoo between them.
"""
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timezone

import requests

from common import Odoo, expect, save_evidence, wait_for
from faults import arm, armed, disarm, journal
from replay import Fixture

DELIVERED = (1, 0, 1, 8, 0, 8)  # sales, open and done transfers, on hand, reserved, free
# Odoo starts timed work with a precision of one minute, so every attempt can come that much later than it is due.
PATIENCE = 300


def imported():
    """A genuine order for two of ten units. Both notifications of a new order are processed, so none can interfere."""
    fixture = Fixture()
    fixture.order_id = fixture.store.order([(fixture.external_product, 2)])["id"]
    wait_for("the import and both notifications", lambda: {"order.created", "order.updated"} <= {
        e["topic"] for e in fixture.events() if e["state"] == "done"})
    expect(fixture.measure() == (1, 1, 0, 10, 2, 8), f"unexpected start: {fixture.measure()}")
    return fixture


def ship(fixture):
    result = fixture.warehouse_user("stock.picking", "button_validate", fixture.binding()[0]["picking_ids"])
    expect(result is True, f"validation asked for more input: {result}")


def update(fixture):
    jobs = fixture.operator.search_read(
        "relay.outbound", [("order_id.external_id", "=", str(fixture.order_id))],
        ["state", "attempts", "message", "last_error", "next_attempt_at"])
    expect(len(jobs) == 1, f"{len(jobs)} store updates exist for one delivery")
    return jobs[0]


def store_status(fixture):
    return fixture.store.call("GET", f"/orders/{fixture.order_id}")["status"]


def still_waiting(fixture, status):
    """Odoo must not claim more than it knows."""
    job, state = update(fixture), fixture.binding()[0]["state"]
    expect((job["state"], state) == ("pending", "delivered"), f"Odoo already shows {job['state']}, {state}")
    expect(store_status(fixture) == status, f"the store shows {store_status(fixture)}, not {status}")
    return job


def first_failure(fixture):
    return wait_for("the first failed attempt", lambda: next((j for j in [update(fixture)] if j["last_error"]), None))


def writes_sent(order_id):
    return [call["answer"] for call in journal(order_id, "request", method="PUT")]


def another_run():
    """Wait until Odoo has looked for store updates once more, so "it was not repeated" is an observation."""
    admin = Odoo("admin")
    [action] = admin.search_read("ir.model.data", [("module", "=", "order_relay"), ("name", "=", "cron_outbound")], ["res_id"])

    def last_run():
        return admin("ir.cron", "read", [action["res_id"]], ["lastcall"])[0]["lastcall"]

    before = last_run()
    wait_for("the next scheduled run", lambda: last_run() != before, timeout=PATIENCE)


def given_up(fixture, *, attempts, error, writes):
    """The other ending: Odoo stopped, says why, asks a person, and leaves the store order as it is."""
    job = wait_for("Odoo to give up", lambda: next(
        (j for j in [update(fixture)] if j["state"] == "failed"), None), timeout=PATIENCE)
    expect(job["attempts"] == attempts and error in job["last_error"], f"the update ended as {job}")
    another_run()
    order, binding = fixture.order_id, fixture.binding()[0]
    expect(update(fixture) == job, f"the stopped update went on: {update(fixture)}")
    expect(binding["state"] == "delivered" and fixture.problems() == {"outbound_failed"}, f"not in review: {binding}")
    expect(writes_sent(order) == writes, f"writes that reached the store: {writes_sent(order)}, expected {writes}")
    expect(store_status(fixture) == "processing" and not journal(order, "status", to="completed"), "the store order was changed")
    expect(fixture.measure() == DELIVERED, f"native records: {fixture.measure()}")
    return {**job, "review": binding["issue_detail"]}


def retry(fixture):
    """The operator's own button."""
    answer = fixture.operator("relay.order", "action_retry_store_update", [fixture.binding()[0]["id"]])
    expect(answer["status"] == "queued", f"the retry was not accepted: {answer['message']}")


def finished(fixture, *, attempts, writes, reviews=0):
    """The common ending: completed once in the store, nothing left for a person to do, stock moved once."""
    job = wait_for("the store update to finish", lambda: next(
        (j for j in [update(fixture)] if j["state"] != "pending"), None), timeout=PATIENCE)
    # The store announces the completed status. That echo must not start anything new.
    order = fixture.order_id
    wait_for("the store's echo", lambda: fixture.operator("relay.event", "search_count", [
        ("external_id", "=", str(order)), ("claimed_status", "=", "completed"), ("state", "=", "done")]))
    binding = fixture.binding()[0]
    puts = writes_sent(order)
    changes = [(c["from"], c["to"], c["user"]) for c in journal(order, "status", to="completed")]
    warnings = fixture.operator("relay.log", "search_count", [
        ("order_id.external_id", "=", str(order)), ("kind", "=", "warning")])
    expect((job["state"], job["attempts"]) == ("done", attempts), f"the update ended as {job}")
    expect(binding["state"] == "completed" and not fixture.problems(), f"still needs a person: {binding}")
    expect(warnings == reviews, f"{warnings} reviews were opened, expected {reviews}")
    expect(store_status(fixture) == "completed", "the store order is not completed")
    expect(puts == writes, f"writes that reached the store: {puts}, expected {writes}")
    expect(changes == [("processing", "completed", "orderrelay-integration")], f"completed more than once: {changes}")
    expect(fixture.measure() == DELIVERED, f"native records: {fixture.measure()}")
    return job


def lost_answer():
    fixture = imported()
    with armed(fixture.order_id, PUT=["hold"]):
        ship(fixture)
        wait_for("the store to hold its answer", lambda: journal(fixture.order_id, "held"))
        still_waiting(fixture, "completed")
        job = wait_for("Odoo to give up waiting", lambda: next((j for j in [update(fixture)] if j["last_error"]), None))
        still_waiting(fixture, "completed")
    expect(job["last_error"].startswith("No answer from the store"), f"unexpected error: {job['last_error']}")
    job = finished(fixture, attempts=2, writes=["hold"])
    expect("answer was lost" in job["message"], f"unexpected message: {job['message']}")
    save_evidence("lost_answer", {"order": fixture.order_id, "update": job, "journal": journal(fixture.order_id)})
    print(f"Order {fixture.order_id}: the answer was lost, attempt 2 confirmed it, 1 write reached the store")


def store_down():
    fixture = imported()
    order = fixture.order_id
    base = fixture.operator.search_read("relay.store", [("code", "=", "PINE")], ["retry_base_seconds"])[0]["retry_base_seconds"]
    with armed(order, PUT=["unavailable"], GET=["normal", "unavailable"]) as plan:
        ship(fixture)
        job = first_failure(fixture)
        expect("HTTP 503" in job["last_error"], f"unexpected error: {job['last_error']}")
        still_waiting(fixture, "processing")  # read with another key, which the fault does not touch
        # Nobody can use the integration's key, and so the fault, through the published port.
        calls, key = len(journal(order, "request")), (os.environ["RELAY_API_KEY"], os.environ["RELAY_API_SECRET"])
        refused = requests.get(f"http://gateway:8080/wp-json/wc/v3/orders/{order}", auth=key, timeout=20).status_code
        expect(refused == 401, f"the published port answered HTTP {refused}")
        expect(len(journal(order, "request")) == calls, "a request from the published port was counted")
        job = finished(fixture, attempts=3, writes=["unavailable", "normal"])
    reads = [call["at"] for call in journal(order, "request", method="GET", plan=plan)]
    refused_at = journal(order, "request", method="PUT")[0]["at"]
    waits = [round(reads[1] - refused_at, 1), round(reads[2] - reads[1], 1)]
    # Odoo stores whole seconds, so a wait can look up to one second shorter.
    expect(waits[0] >= base - 1 and waits[1] >= 2 * base - 1, f"no growing pause between attempts: {waits}")
    save_evidence("store_down", {"order": order, "update": job, "waits": waits, "journal": journal(order)})
    print(f"Order {order}: two answers were HTTP 503, attempts waited {waits[0]} s and {waits[1]} s, then completed once")


@contextmanager
def attempt_limit(number):
    """An administrator lowers the store's limit for a while. Nothing else that runs meanwhile may fail this often."""
    admin = Odoo("admin")
    [store] = admin.search_read("relay.store", [("code", "=", "PINE")], ["max_attempts"])
    admin("relay.store", "write", [store["id"]], {"max_attempts": number})
    try:
        yield
    finally:
        admin("relay.store", "write", [store["id"]], {"max_attempts": store["max_attempts"]})


def retry_limit():
    fixture = imported()
    order = fixture.order_id
    with attempt_limit(3), armed(order, PUT=["unavailable"] * 20):  # it would never recover by itself
        ship(fixture)
        stopped = given_up(fixture, attempts=3, error="HTTP 503", writes=["unavailable"] * 3)
        expect(stopped["review"].startswith("Gave up after 3 attempts"), f"unexpected review: {stopped['review']}")
    retry(fixture)
    job = finished(fixture, attempts=1, writes=["unavailable"] * 3 + ["normal"], reviews=1)
    save_evidence("retry_limit", {"order": order, "stopped": stopped, "resumed": job, "journal": journal(order)})
    print(f"Order {order}: gave up after 3 answers of HTTP 503, store untouched and in review; the operator's retry completed it once")


def refused():
    fixture = imported()
    order = fixture.order_id
    with armed(order, PUT=["refuse"]):
        ship(fixture)
        stopped = given_up(fixture, attempts=1, error="HTTP 400", writes=["refuse"])
    retry(fixture)
    job = finished(fixture, attempts=1, writes=["refuse", "normal"], reviews=1)
    save_evidence("refused_update", {"order": order, "stopped": stopped, "resumed": job, "journal": journal(order)})
    print(f"Order {order}: WooCommerce refused with HTTP 400, 1 attempt and no repeat, in review; the operator's retry completed it once")


def dropped():
    fixture = imported()
    order = fixture.order_id
    with armed(order, GET=["drop"], PUT=["drop"]):
        ship(fixture)
        job = first_failure(fixture)
        expect(job["last_error"] == "No answer from the store (ConnectionError)", f"unexpected error: {job['last_error']}")
        still_waiting(fixture, "processing")
        job = finished(fixture, attempts=3, writes=["drop", "normal"])
    save_evidence("dropped_connection", {"order": order, "update": job, "journal": journal(order)})
    print(f"Order {order}: the connection dropped before a read and before a write, attempt 3 completed it, 1 write landed")


def unexpected_import():
    """Bad answers with HTTP 200 while a new order is read. One of them is another, perfectly importable order."""
    fixture = imported()
    other, before = fixture.binding()[0], fixture.measure()
    other_id = fixture.order_id
    order = fixture.store.order([(fixture.external_product, 2)], status="pending")
    fixture.order_id = order["id"]
    fixture.settled(2)  # created and updated: not ready, so nothing to import yet
    expect(not fixture.binding()[0]["sale_order_id"], "an unpaid order was imported")
    with armed(order["id"], GET=["html", "cut", "other"], other=other_id) as plan:
        fixture.store.call("PUT", f"/orders/{order['id']}", json={"status": "processing"})
        wait_for("the review", lambda: fixture.problems() == {"source_invalid"}, timeout=PATIENCE)
        reads = [call["answer"] for call in journal(order["id"], "request", plan=plan)]
        [binding], events = fixture.binding(), fixture.settled(3)
    expect(reads == ["html", "cut", "other"], f"the store was read as {reads}")
    expect("different order" in binding["issue_detail"], f"unexpected review: {binding['issue_detail']}")
    expect((binding["state"], binding["sale_order_id"]) == ("new", False), f"imported from a bad answer: {binding}")
    expect(events[-1]["attempts"] == 3, f"unexpected attempts: {events}")
    expect(fixture.measure() == before, f"a bad answer changed native records: {fixture.measure()}")
    fixture.store.call("PUT", f"/orders/{order['id']}", json={"customer_note": "Please ring twice"})
    wait_for("the import", lambda: fixture.binding()[0]["sale_order_id"])
    events = fixture.settled(4)
    expect([e["outcome"] for e in events].count("imported") == 1 and not fixture.problems(), f"not imported once: {events}")
    expect(fixture.measure() == (2, 2, 0, 10, 4, 6), f"native records: {fixture.measure()}")
    fixture.order_id = other_id
    expect(fixture.binding() == [other], "the other order was touched")
    save_evidence("unexpected_import", {"order": order["id"], "answers": reads, "review": binding, "events": events})
    print(f"Order {order['id']}: a web page, half a JSON and order {other_id} imported nothing; the next correct answer did, once")


def unexpected_update():
    """Bad answers with HTTP 200 while an order is completed. One shows a different order that is already completed."""
    fixture = imported()
    order = fixture.order_id
    twin = fixture.store.order([(fixture.external_product, 2)], status="completed")["id"]
    with armed(order, GET=["other"], PUT=["html"], other=twin):
        ship(fixture)
        stopped = given_up(fixture, attempts=1, error="changed after delivery", writes=[])
        retry(fixture)
        job = first_failure(fixture)
        expect("other than JSON" in job["last_error"], f"unexpected error: {job['last_error']}")
        still_waiting(fixture, "processing")
        job = finished(fixture, attempts=2, writes=["html", "normal"], reviews=1)
    save_evidence("unexpected_update", {
        "order": order, "completed_twin": twin, "stopped": stopped, "resumed": job, "journal": journal(order)})
    print(f"Order {order}: neither the completed order {twin} nor a web page with HTTP 200 counted as success; completed once, 1 write")


def death_start():
    """Return while the store has done the work and Odoo is still waiting for the answer.

    Also prepares a product, so that notifications.py can sell it while Odoo is dead.
    """
    fixture, spare = imported(), Fixture()
    arm(fixture.order_id, PUT=["hold"])  # released by death-finish, or by the store after 50 seconds
    ship(fixture)
    wait_for("the store to hold its answer", lambda: journal(fixture.order_id, "held"), interval=0.1)
    print(fixture.order_id, spare.external_product[0])


def death_finish(order_id):
    disarm(order_id)
    fixture = Fixture(order_id)
    job = still_waiting(fixture, "completed")
    expect(job["attempts"] == 1 and not job["last_error"], f"Odoo was not killed in the middle of the update: {job}")
    lease = datetime.fromisoformat(job["next_attempt_at"]).replace(tzinfo=timezone.utc).timestamp()
    calls = len(journal(order_id, "request"))
    # This waits for the product's real lease of 120 seconds.
    job = finished(fixture, attempts=2, writes=["hold"])
    expect("answer was lost" in job["message"], f"unexpected message: {job['message']}")
    resumed = journal(order_id, "request")[calls]["at"]
    expect(resumed >= lease, f"the work was taken over {lease - resumed:.0f} s before its lease ended")
    save_evidence("worker_death", {"order": order_id, "update": job, "lease_end": lease, "journal": journal(order_id)})
    print(f"Order {order_id}: worker killed, taken over {resumed - lease:.0f} s after its lease ended, 1 write in the store")


if __name__ == "__main__":
    commands = {"lost-answer": lost_answer, "store-down": store_down, "retry-limit": retry_limit, "refused": refused,
                "dropped": dropped, "unexpected-import": unexpected_import, "unexpected-update": unexpected_update,
                "death-start": death_start, "death-finish": death_finish}
    commands[sys.argv[1]](*sys.argv[2:])
