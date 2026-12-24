"""Live checks that need the real store: boundaries (A10), paging (A09), outage recovery (A05), stale approval (A06),
state (A01).

Usage: checks.py boundaries | paging | outage-order | outage-recover ORDER | stale | state
"""
import json
import os
import sys
import uuid

import requests

from common import CA, INTAKE, STORE, Odoo, Store, captured_deliveries, deliver, expect, new_sku, save_evidence, sign, wait_for
from recover import SILENT, drop_order
from replay import Fixture


def scan(operator, store_id):
    scan_id = operator("relay.store", "action_check_now", [store_id])["scan_id"]
    return wait_for("the store check", lambda: next(iter(operator.search_read(
        "relay.scan", [("id", "=", scan_id), ("state", "=", "done")],
        ["pages", "seen_count", "flagged_order_ids", "window_start", "window_end"])), None), timeout=90)


def store_record():
    return Odoo("admin").search_read("relay.store", [("code", "=", "PINE")], ["scan_page_size"])[0]


def boundaries():
    def status(url, **kwargs):
        return requests.get(url, timeout=20, allow_redirects=False, **kwargs).status_code

    integration = (os.environ["RELAY_API_KEY"], os.environ["RELAY_API_SECRET"])
    body = json.dumps({"id": 1, "status": "processing"}).encode()
    headers = {"Content-Type": "application/json", "X-WC-Webhook-Topic": "order.updated",
               "X-WC-Webhook-Delivery-ID": uuid.uuid4().hex, "X-WC-Webhook-Signature": sign(body)}
    unmatched = {**headers, "X-WC-Webhook-Signature": sign(body + b" ")}
    before = Odoo("operator")("relay.event", "search_count", [])
    # The gateway's host-facing listeners are reached by service name here; ports are the container's.
    results = {
        "integration key reads orders over TLS": (status(f"{STORE}/orders", auth=integration, verify=CA), 200),
        "integration key reads customers": (status(f"{STORE}/customers", auth=integration, verify=CA), 403),
        "integration key reads settings": (status(f"{STORE}/settings/general", auth=integration, verify=CA), 403),
        "integration key reads webhooks": (status(f"{STORE}/webhooks", auth=integration, verify=CA), 403),
        "key without TLS": (status("http://gateway:8080/wp-json/wc/v3/orders", auth=integration), 401),
        "forged TLS header without TLS": (status(
            "http://gateway:8080/wp-json/wc/v3/orders", auth=integration, headers={"X-Forwarded-Proto": "https"}), 401),
        "webhook intake from the host side": (
            status("http://gateway:8069" + INTAKE.split(".internal", 1)[1]), 404),
        "fault injection address from a client": (
            status(f"{STORE.split('/wp-json', 1)[0]}/connection-drop", auth=integration, verify=CA), 404),
        "wrong signature": (deliver(body, unmatched)[0], 401),
        "malformed but signed": (deliver(b"[]", {**headers, "X-WC-Webhook-Signature": sign(b"[]")})[0], 400),
    }
    for name, (actual, wanted) in results.items():
        print(f"  {name:<42} HTTP {actual}")
        expect(actual == wanted, f"{name}: expected HTTP {wanted}, got {actual}")
    expect(Odoo("operator")("relay.event", "search_count", []) >= before, "events disappeared")
    try:
        requests.get(f"{STORE}/orders", timeout=20)  # without the project CA
    except requests.exceptions.SSLError:
        print(f"  {'client without the project CA':<42} refused by TLS")
    else:
        expect(False, "TLS verification accepted an unknown CA")
    print(f"  {len(results) + 1} boundaries held")
    save_evidence("boundaries", {name: actual for name, (actual, _) in results.items()})


def paging():
    store, operator, admin = Store(), Odoo("operator"), Odoo("admin")
    record = store_record()
    scan(operator, record["id"])  # start from a fresh checkpoint
    # One unit each of an unmapped product: this test is about finding orders, not about stock.
    item = store.call("POST", "/products", json={"name": "Paging Card", "sku": new_sku("PG"), "regular_price": "1.00"})
    placed = {drop_order(store, [((item["id"], 0), 1)])["id"] for _ in range(5)}
    admin("relay.store", "write", [record["id"]], {"scan_page_size": 2})
    try:
        result = scan(operator, record["id"])
    finally:
        admin("relay.store", "write", [record["id"]], {"scan_page_size": record["scan_page_size"]})
    flagged = operator("relay.order", "read", result["flagged_order_ids"], ["external_id"])
    found = {int(o["external_id"]) for o in flagged}
    expect(placed <= found, f"missed {sorted(placed - found)}")
    expect(result["pages"] >= 3, f"only {result['pages']} pages were read")
    expect(operator("relay.order", "search_count", [("external_id", "in", [str(i) for i in placed])]) == 5, "duplicate bindings")
    print(f"  5 unannounced orders found over {result['pages']} real pages of 2; {result['seen_count']} orders compared")
    save_evidence("paging", {**result, "placed": sorted(placed)})


def outage_order():
    """Place an order while Odoo is down. The store's own deliveries fail, as in a real outage."""
    store = Store()
    order = store.order([(store.product("PLN-27-SND"), 1)])
    failed = wait_for("the failed deliveries", lambda: captured_deliveries(order["id"]))
    expect(all(d["status"] != 200 for d in failed), "a delivery succeeded although Odoo was stopped")
    print(order["id"])


def outage_recover(order_id):
    operator = Odoo("operator")
    domain = [("external_id", "=", order_id)]
    expect(not operator.search_read("relay.order", domain, ["id"]), "Odoo knows an order it cannot have heard about")
    scan(operator, store_record()["id"])
    order = operator.search_read("relay.order", domain, ["issue_code"])[0]
    expect(order["issue_code"] == "missing", f"unexpected reason {order['issue_code']}")
    preview = operator("relay.order", "action_preview", [order["id"]])
    outcome = [operator("relay.order", "action_approve", [order["id"]], preview["preview_id"], "outage")["status"] for _ in range(2)]
    expect(outcome == ["imported", "no_change"], f"approvals gave {outcome}")
    print(f"  order {order_id}, placed while Odoo was down: found by the check, imported once, second approval harmless")
    save_evidence("outage", {"order": order_id, "outcomes": outcome})


def stale():
    """The order changes in the store between preview and approval, and its notification has not arrived yet."""
    fixture = Fixture(mapped=False)
    order = fixture.store.order([(fixture.external_product, 4)])
    fixture.order_id = order["id"]
    fixture.settled(2)
    expect(fixture.problems() == {"product_unmapped"}, f"open problems: {fixture.problems()}")
    binding_id, operator, supervisor = fixture.binding()[0]["id"], fixture.operator, Odoo("supervisor")
    [line] = supervisor.search_read("relay.order.line", [("order_id", "=", binding_id)], ["sku"])
    supervisor("relay.order", "action_map_product", [binding_id], line["id"], fixture.product_id)

    def approve(preview):
        return operator("relay.order", "action_approve", [binding_id], preview["preview_id"], "stale check")["status"]

    first = operator("relay.order", "action_preview", [binding_id])
    announced = len(captured_deliveries(order["id"]))
    [item] = order["line_items"]
    fixture.store.call("PUT", f"/orders/{order['id']}", json={
        "line_items": [{"id": item["id"], "quantity": 3, "subtotal": "37.50", "total": "37.50"}], "meta_data": [SILENT]})
    refused = [approve(first), approve(first)]
    expect(refused == ["stale", "stale"], f"approving the outdated preview gave {refused}")
    expect(not fixture.binding()[0]["sale_order_id"], "a sale exists")
    expect(fixture.measure() == (0, 0, 0, 10, 0, 10), f"native records: {fixture.measure()}")
    second = operator("relay.order", "action_preview", [binding_id])
    accepted = [approve(second), approve(second)]
    expect(accepted == ["imported", "no_change"], f"approving the new preview gave {accepted}")
    expect(fixture.measure() == (1, 1, 0, 10, 3, 7), f"native records: {fixture.measure()}")
    expect(len(captured_deliveries(order["id"])) == announced, "the change was announced, so this proves nothing about approvals")
    save_evidence("stale_approval", {"order": order["id"], "outdated": refused, "new": accepted})
    print(f"  order {order['id']} changed from 4 to 3 units after its preview: approval refused, nothing created; "
          "a new preview was imported once")


def state():
    """Print a fingerprint of everything a second bootstrap must not change."""
    admin, store = Odoo("admin"), Store()
    bindings = admin.search_read("relay.order", [], ["external_id", "sale_order_id"], order="id")
    hooks = store.call("GET", "/webhooks", params={"per_page": 100})
    print(json.dumps({
        "bindings": [[b["external_id"], b["sale_order_id"] and b["sale_order_id"][0]] for b in bindings],
        "topics": sorted(h["topic"] for h in hooks if h["status"] == "active"),
        "seeds": {m: admin(m, "search_count", []) for m in (
            "relay.store", "relay.product.map", "relay.customer.map", "res.users", "product.product")},
        "store_products": len(store.call("GET", "/products", params={"per_page": 100})),
        "store_customers": len(store.call("GET", "/customers", params={"per_page": 100})),
        "store_orders": len(store.call("GET", "/orders", params={"per_page": 100})),
    }))


if __name__ == "__main__":
    commands = {"boundaries": boundaries, "paging": paging, "outage-order": outage_order,
                "outage-recover": outage_recover, "stale": stale, "state": state}
    commands[sys.argv[1]](*sys.argv[2:])
