"""Notifications at the worst moment: late and out of order (A03), all at once (A04), while the store is down (A05).

Usage: notifications.py lost PRODUCT | late ORDER | burst
       notifications.py outage-import | outage-order ORDER | outage-wait ORDER NEW | outage-finish ORDER NEW

tools/orderrelay.py stops and starts the real services between the commands that belong together.
"""
import json
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

from checks import scan
from common import Odoo, Store, captured_deliveries, deliver, expect, save_evidence, sign, wait_for
from failures import DELIVERED, attempt_limit, finished, first_failure, imported, ship, update, writes_sent
from recover import drop_order
from replay import Fixture


def genuine(order_id):
    """The store's own notifications of a new order, by topic."""
    return {d["headers"]["X-WC-Webhook-Topic"]: d for d in captured_deliveries(order_id)}


def lost(product_id):
    """Sell something while Odoo is dead. The store sends its notifications once and does not repeat them."""
    order = Store().order([((int(product_id), 0), 2)])["id"]
    sent = wait_for("both failed notifications", lambda: len(genuine(order)) == 2 and genuine(order))
    expect(all(d["status"] != 200 for d in sent.values()), "a notification arrived although Odoo was killed")
    print(order)


def late(order_id):
    """The lost originals arrive after all, unchanged and with their own signature: the second first, the first last."""
    originals, operator = genuine(order_id), Odoo("operator")
    expect(not operator.search_read("relay.order", [("external_id", "=", order_id)], ["id"]), "Odoo already knows the order")

    def resend(notification):
        code, answer = deliver(notification["body"].encode(), notification["headers"])
        expect(code == 200, f"the original was refused: HTTP {code} {answer}")
        return answer["result"]

    answers = [resend(originals["order.updated"])]
    wait_for("the import", lambda: operator.search_read(
        "relay.order", [("external_id", "=", order_id), ("sale_order_id", "!=", False)], ["id"]))
    fixture = Fixture(order_id)
    ship(fixture)
    finished(fixture, attempts=1, writes=["normal"])
    fixture.settled(2)
    before = fixture.binding(), fixture.measure(), len(fixture.events())
    expect(before[0][0]["source_status"] == "completed", f"unexpected state: {before[0]}")
    answers.append(resend(originals["order.created"]))  # older than everything Odoo knows, and never seen before
    created = fixture.settled(before[2] + 1)[-1]
    expect((created["topic"], created["outcome"]) == ("order.created", "no_change"), f"the late original did something: {created}")
    repeats = [resend(d) for d in captured_deliveries(order_id)]
    expect(answers == ["accepted"] * 2 and repeats == ["repeated"] * 3, f"unexpected answers: {answers}, {repeats}")
    events = fixture.settled(before[2] + 4)
    expect((fixture.binding(), fixture.measure()) == before[:2], f"moved backwards: {fixture.binding()}, {fixture.measure()}")
    expect(update(fixture)["state"] == "done" and writes_sent(order_id) == ["normal"], "the store was written to again")
    save_evidence("late_notifications", {"order": order_id, "binding": fixture.binding(), "events": events})
    print(f"Order {order_id}: imported by its second original, completed, then its first original and 3 repeats changed nothing")


def burst():
    """Eight orders of one unit. Everything that can import or flag them is released at the same instant."""
    fixture = Fixture()
    store, operator = fixture.store, fixture.operator

    def place():
        return [drop_order(store, [(fixture.external_product, 1)]) for _ in range(4)]

    def bindings(orders):
        return operator.search_read("relay.order", [("external_id", "in", [str(o["id"]) for o in orders])], [
            "sale_order_id", "issue_code", "external_id"])

    known = place()
    scan(operator, fixture.connection["id"])
    previews = [(b["id"], operator("relay.order", "action_preview", [b["id"]])["preview_id"]) for b in bindings(known)]
    expect(len(previews) == 4, f"the check found {len(previews)} of 4 orders")
    orders = known + place()  # Odoo has never heard of the second four
    # Signed here with the store's secret, because the store itself keeps quiet about these orders.
    bodies = [json.dumps(store.call("GET", f"/orders/{o['id']}")).encode() for o in orders]
    sessions = [Odoo("operator") for _ in range(5)]

    def notify(body, topic):
        return deliver(body, {
            "Content-Type": "application/json", "X-WC-Webhook-Topic": topic, "X-WC-Webhook-Delivery-ID": uuid.uuid4().hex,
            "X-WC-Webhook-Signature": sign(body)})[0]

    def approve(session, order_id, preview_id):
        return session("relay.order", "action_approve", [order_id], preview_id, "burst")["status"]

    work = [(notify, body, topic) for body in bodies for topic in ("order.created", "order.updated") * 2]
    work += [(approve, session, *preview) for session, preview in zip(sessions, previews, strict=False)]
    work += [(sessions[4], "relay.store", "action_check_now", [fixture.connection["id"]])]
    start = threading.Barrier(len(work), timeout=60)

    def together(job):
        start.wait()
        return job[0](*job[1:])

    with ThreadPoolExecutor(len(work)) as pool:
        results = list(pool.map(together, work))
    accepted, approvals, check = results[:32], results[32:36], results[36]
    expect(accepted == [200] * 32, f"a notification was refused: {accepted}")
    expect(set(approvals) <= {"imported", "no_change"}, f"approvals gave {approvals}")

    domain = [("external_id", "in", [str(o["id"]) for o in orders])]
    events = wait_for("all notifications", lambda: next((found for found in [operator.search_read(
        "relay.event", domain, ["state", "outcome", "attempts", "message"])] if all(
            e["state"] != "pending" for e in found)), None), timeout=120)
    finished_check = wait_for("the store check", lambda: next(iter(operator.search_read(
        "relay.scan", [("id", "=", check["scan_id"]), ("state", "!=", "pending")], ["state", "attempts", "last_error"])), None))
    expect(len(events) == 32 and all(e["state"] == "done" for e in events), f"a notification failed: {events}")
    expect(finished_check["state"] == "done" and not finished_check["last_error"], f"the check failed: {finished_check}")
    found = bindings(orders)
    sales = {b["sale_order_id"][0] for b in found if b["sale_order_id"]}
    expect(len(found) == len(sales) == 8 and not any(b["issue_code"] for b in found), f"not one clean sale each: {found}")
    expect(fixture.measure() == (8, 8, 0, 10, 8, 2), f"native records: {fixture.measure()}")
    imports = [e["outcome"] for e in events].count("imported") + approvals.count("imported")
    expect(imports == 8, f"{imports} imports were reported for 8 orders")
    retried = sum(1 for e in events if e["attempts"] > 1 or "concurrent worker" in (e["message"] or ""))
    save_evidence("burst", {"orders": [o["id"] for o in orders], "approvals": approvals, "events": events, "check": finished_check})
    print(f"32 notifications, 4 approvals and a store check at once for 8 orders: 8 sales, 8 units reserved, 0 failed jobs, "
          f"{approvals.count('imported')} imported by approval, {retried} notifications gave way to another worker first")


def outage_import():
    print(imported().order_id)


def outage_order(order_id):
    """A second order of the same product, placed while the store's background queue is paused."""
    store = Store()
    [item] = store.call("GET", f"/orders/{order_id}")["line_items"]
    print(store.order([((item["product_id"], 0), 2)])["id"])


def outage_wait(order_id, new_id):
    """The store still sends notifications, but its API is gone: Odoo hears about the new order and cannot read it."""
    fixture = Fixture(order_id)
    fixture.order_id = new_id
    with attempt_limit(2):
        events = wait_for("the notifications to be given up", lambda: next((found for found in [fixture.events()] if len(
            found) == 2 and all(e["state"] == "failed" for e in found)), None), timeout=300)
    [binding] = fixture.binding()
    expect(fixture.problems() == {"store_unreachable"} and not binding["sale_order_id"], f"unexpected review: {binding}")
    expect(max(e["attempts"] for e in events) == 2, f"unexpected attempts: {events}")
    fixture.order_id = order_id
    ship(fixture)
    job = first_failure(fixture)
    expect((job["state"], fixture.binding()[0]["state"]) == ("pending", "delivered"), f"unexpected update: {job}")
    print(f"{binding['issue_detail']}; the update of order {order_id} waits: {job['last_error']}")


def outage_finish(order_id, new_id):
    fixture = Fixture(order_id)
    operator = fixture.operator
    fixture.order_id = new_id
    [binding] = fixture.binding()
    result = scan(operator, fixture.connection["id"])
    expect(binding["id"] in result["flagged_order_ids"], "the check did not find the order")
    events = fixture.events()
    expect({(e["state"], e["message"]) for e in events} == {
        ("done", "Gave up at first; settled by a later read of the store")}, f"notifications are not settled: {events}")
    expect(fixture.problems() == {"missing"}, f"open problems: {fixture.problems()}")

    fixture.order_id = order_id
    attempts = wait_for("the store update", lambda: next(
        (j for j in [update(fixture)] if j["state"] != "pending"), None), timeout=300)["attempts"]
    expect(attempts >= 2, "the update never met the outage")
    job = finished(fixture, attempts=attempts, writes=["normal"])

    fixture.order_id = new_id
    preview = operator("relay.order", "action_preview", [binding["id"]])
    outcome = [operator("relay.order", "action_approve", [binding["id"]], preview["preview_id"], "outage")["status"] for _ in range(2)]
    expect(outcome == ["imported", "no_change"], f"approvals gave {outcome}")
    both = (2, 1, 1, 8, 2, 6)
    expect(fixture.measure() == both and not fixture.problems(), f"native records: {fixture.measure()}")
    save_evidence("store_outage", {"shipped": order_id, "update": job, "new": new_id, "events": events, "table": [DELIVERED, both]})
    print(f"Store back: order {order_id} completed on attempt {attempts} with 1 write; one check settled the "
          f"{len(events)} notifications given up for order {new_id}, then it was imported once")


if __name__ == "__main__":
    commands = {"lost": lost, "late": late, "burst": burst, "outage-import": outage_import, "outage-order": outage_order,
                "outage-wait": outage_wait, "outage-finish": outage_finish}
    commands[sys.argv[1]](*sys.argv[2:])
