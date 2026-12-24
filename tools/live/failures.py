"""Break the real store, and the worker, while Odoo completes an order there (A08).

Usage: failures.py lost-answer | store-down | death-start | death-finish ORDER

The counts come from the store's own journal, so Odoo is not asked how often it wrote. The two death commands belong
together: tools/orderrelay.py kills Odoo between them.
"""
import os
import sys
from datetime import datetime, timezone

import requests

from common import expect, save_evidence, wait_for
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


def finished(fixture, *, attempts, writes):
    """The common ending: completed once in the store, nothing for a person to do, stock moved once."""
    job = wait_for("the store update to finish", lambda: next(
        (j for j in [update(fixture)] if j["state"] != "pending"), None), timeout=PATIENCE)
    # The store announces the completed status. That echo must not start anything new.
    order = fixture.order_id
    wait_for("the store's echo", lambda: fixture.operator("relay.event", "search_count", [
        ("external_id", "=", str(order)), ("claimed_status", "=", "completed"), ("state", "=", "done")]))
    binding = fixture.binding()[0]
    puts = [call["answer"] for call in journal(order, "request", method="PUT")]
    changes = [(c["from"], c["to"], c["user"]) for c in journal(order, "status", to="completed")]
    warnings = fixture.operator("relay.log", "search_count", [
        ("order_id.external_id", "=", str(order)), ("kind", "=", "warning")])
    expect((job["state"], job["attempts"]) == ("done", attempts), f"the update ended as {job}")
    expect(binding["state"] == "completed" and not binding["issue_code"] and not warnings, f"needed a person: {binding}")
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
        job = wait_for("the first failure", lambda: next((j for j in [update(fixture)] if j["last_error"]), None))
        expect("HTTP 503" in job["last_error"], f"unexpected error: {job['last_error']}")
        still_waiting(fixture, "processing")  # read with another key, which the fault does not touch
        # Nobody can use the integration's key, and so the fault, through the published port.
        calls, key = len(journal(order, "request")), (os.environ["RELAY_API_KEY"], os.environ["RELAY_API_SECRET"])
        refused = requests.get(f"http://gateway:8080/wp-json/wc/v3/orders/{order}", auth=key, timeout=20).status_code
        expect(refused == 401, f"the published port answered HTTP {refused}")
        expect(len(journal(order, "request")) == calls, "a request from the published port was counted")
        job = finished(fixture, attempts=3, writes=["unavailable", "normal"])
    reads = [call["at"] for call in journal(order, "request", method="GET", plan=plan)]
    first_failure = journal(order, "request", method="PUT")[0]["at"]
    waits = [round(reads[1] - first_failure, 1), round(reads[2] - reads[1], 1)]
    # Odoo stores whole seconds, so a wait can look up to one second shorter.
    expect(waits[0] >= base - 1 and waits[1] >= 2 * base - 1, f"no growing pause between attempts: {waits}")
    save_evidence("store_down", {"order": order, "update": job, "waits": waits, "journal": journal(order)})
    print(f"Order {order}: two answers were HTTP 503, attempts waited {waits[0]} s and {waits[1]} s, then completed once")


def death_start():
    """Return while the store has done the work and Odoo is still waiting for the answer."""
    fixture = imported()
    arm(fixture.order_id, PUT=["hold"])  # released by death-finish, or by the store after 50 seconds
    ship(fixture)
    wait_for("the store to hold its answer", lambda: journal(fixture.order_id, "held"), interval=0.1)
    print(fixture.order_id)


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
    commands = {"lost-answer": lost_answer, "store-down": store_down,
                "death-start": death_start, "death-finish": death_finish}
    commands[sys.argv[1]](*sys.argv[2:])
