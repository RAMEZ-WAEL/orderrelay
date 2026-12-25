"""Ten notifications, one sale (A03).

Each run creates its own SKU with ten units, so earlier runs cannot influence the numbers. Every figure is
read from native Odoo records; the expected table is only compared with them.
"""
import threading
import uuid

from common import ODOO_URL, Odoo, Store, captured_deliveries, deliver, expect, new_sku, save_evidence, wait_for

STAGES = {
    "Initial isolated fixture": (0, 0, 0, 10, 0, 10),
    "First accepted import": (1, 1, 0, 10, 2, 8),
    "After all duplicates are processed": (1, 1, 0, 10, 2, 8),
    "After the warehouse validates delivery": (1, 0, 1, 8, 0, 8),
    "After a late replay following delivery": (1, 0, 1, 8, 0, 8),
}
COLUMNS = ("Sales", "Open transfers", "Done transfers", "On hand", "Reserved", "Free")


class Fixture:
    """A new product with ten units (unless told otherwise) in both systems, or the one an earlier fixture's order was made of."""

    def __init__(self, order_id=None, mapped=True, units=10):
        self.store, self.admin = Store(), Odoo("admin")
        self.operator, self.warehouse_user = Odoo("operator"), Odoo("warehouse")
        self.connection = self.admin.search_read("relay.store", [("code", "=", "PINE")], ["warehouse_id", "company_id"])[0]
        self.warehouse_id = self.connection["warehouse_id"][0]
        warehouse = self.admin("stock.warehouse", "read", [self.warehouse_id], ["lot_stock_id", "view_location_id"])[0]
        self.view_location_id = warehouse["view_location_id"][0]
        self.order_id = order_id
        if order_id:
            self.product_id = self.operator.search_read(
                "relay.order.line", [("order_id.external_id", "=", str(order_id))], ["product_id"])[0]["product_id"][0]
        else:
            self._stock_up(warehouse["lot_stock_id"][0], mapped, units)

    def _stock_up(self, location_id, mapped, units):
        self.sku = new_sku("NB")
        listed = self.store.call("POST", "/products", json={
            "name": "Replay Notebook", "sku": self.sku, "regular_price": "12.50", "manage_stock": True, "stock_quantity": units})
        self.external_product = (listed["id"], 0)
        self.product_id = self.admin("product.product", "create", {
            "name": "Replay Notebook", "default_code": self.sku, "type": "consu", "is_storable": True,
            "list_price": 12.5, "taxes_id": [(5,)]})
        quant = self.admin("stock.quant", "create", {
            "product_id": self.product_id, "location_id": location_id, "inventory_quantity": units,
        }, context={"inventory_mode": True})
        self.admin("stock.quant", "action_apply_inventory", [quant])
        if mapped:
            self.admin("relay.product.map", "create", {
                "store_id": self.connection["id"], "external_product_id": str(listed["id"]), "external_variation_id": "0",
                "external_sku": self.sku, "product_id": self.product_id})

    def measure(self):
        """Native counts as an operator sees them: confirmed sales, transfers, quants, free quantity."""
        read = self.operator.search_read
        lines = read("sale.order.line", [("product_id", "=", self.product_id), ("state", "=", "sale")], ["order_id"])
        moves = read("stock.move", [
            ("product_id", "=", self.product_id), ("picking_code", "=", "outgoing")], ["picking_id", "state"])
        quants = read("stock.quant", [
            ("product_id", "=", self.product_id), ("location_id", "child_of", self.view_location_id)],
            ["quantity", "reserved_quantity"])
        free = self.operator("product.product", "read", [self.product_id], ["free_qty"],
                             context={"warehouse_id": self.warehouse_id})[0]["free_qty"]
        return (
            len({line["order_id"][0] for line in lines}),
            len({m["picking_id"][0] for m in moves if m["state"] not in ("done", "cancel")}),
            len({m["picking_id"][0] for m in moves if m["state"] == "done"}),
            sum(q["quantity"] for q in quants), sum(q["reserved_quantity"] for q in quants), free,
        )

    def events(self):
        return self.operator.search_read(
            "relay.event", [("external_id", "=", str(self.order_id))],
            ["delivery_id", "topic", "state", "outcome", "attempts", "message"], order="id")

    def settled(self, at_least):
        def probe():
            events = self.events()
            return events if len(events) >= at_least and all(e["state"] == "done" for e in events) else None
        return wait_for(f"{at_least} processed notifications", probe)

    def binding(self):
        return self.operator.search_read(
            "relay.order", [("external_id", "=", str(self.order_id))],
            ["state", "issue_code", "issue_detail", "sale_order_id", "picking_ids", "source_status", "source_modified_at"])

    def problems(self):
        """Every open problem of the order, not only the first one shown."""
        found = self.operator.search_read("relay.issue", [("order_id.external_id", "=", str(self.order_id))], ["code"])
        return {problem["code"] for problem in found}


def main():
    fixture, rows = Fixture(), []

    def stage():
        name = list(STAGES)[len(rows)]
        actual = tuple(int(n) if n == int(n) else n for n in fixture.measure())
        rows.append((name, actual))
        print(f"  {name:<42}" + "".join(f"{value:>16}" for value in actual), flush=True)
        expect(actual == STAGES[name], f"{name}: expected {STAGES[name]}, measured {actual}")

    print(f"Fresh fixture {fixture.sku}: ten units in the store's mapped warehouse\n")
    print(f"  {'Point':<42}" + "".join(f"{c:>16}" for c in COLUMNS))
    stage()

    order = fixture.store.order([(fixture.external_product, 2)])
    fixture.order_id = order["id"]
    wait_for("the first import", lambda: next((b for b in fixture.binding() if b["sale_order_id"]), None))
    stage()
    natural = wait_for("the genuine delivery record", lambda: captured_deliveries(order["id"]))
    fixture.settled(len(natural))
    natural = captured_deliveries(order["id"])

    original = next(d for d in natural if d["status"] == 200)
    body, headers = original["body"].encode(), original["headers"]

    def new_id(topic="order.updated"):
        return {**headers, "X-WC-Webhook-Topic": topic, "X-WC-Webhook-Delivery-ID": uuid.uuid4().hex}

    # Nine test deliveries: one exact repeat, two released at the same instant, six more with new IDs.
    answers, barrier = [], threading.Barrier(2, timeout=60)

    def together(extra):
        barrier.wait()
        answers.append(deliver(body, extra))

    answers.append(deliver(body, headers))
    pair = [threading.Thread(target=together, args=(new_id(),)) for _ in range(2)]
    for thread in pair:
        thread.start()
    for thread in pair:
        thread.join()
    answers += [deliver(body, new_id("order.created" if n % 2 else "order.updated")) for n in range(6)]
    expect(len(answers) == 9 and all(code == 200 for code, _ in answers), f"a test delivery was refused: {answers}")
    expect([a["result"] for _, a in answers].count("repeated") == 1, "the exact repeat was not recognised")
    before_delivery = fixture.settled(len(natural) + 9)
    stage()

    binding = fixture.binding()
    expect(len(binding) == 1, f"{len(binding)} bindings exist for one store order")
    picking_id = binding[0]["picking_ids"][0]
    result = fixture.warehouse_user("stock.picking", "button_validate", [picking_id])
    expect(result is True, f"validation asked for more input: {result}")
    stage()
    wait_for("the completed status in the store",
             lambda: fixture.store.call("GET", f"/orders/{order['id']}")["status"] == "completed")
    wait_for("Odoo to confirm the store update", lambda: fixture.binding()[0]["state"] == "completed")
    # The store announces our own status change. That echo must not start anything new.
    echoes = wait_for("the store's echo", lambda: captured_deliveries(order["id"])[len(natural):])
    before_late = fixture.settled(len(natural) + 9 + len(echoes))

    late = [deliver(body, headers), deliver(body, new_id())]
    expect(all(code == 200 for code, _ in late), "the late replay was refused")
    events = fixture.settled(len(before_late) + 2)
    stage()

    binding = fixture.binding()[0]
    expect(binding["state"] == "completed" and not binding["issue_code"], f"unexpected final state {binding}")
    outcomes = {}
    for event in events:
        outcomes[event["outcome"]] = outcomes.get(event["outcome"], 0) + 1
    expect(outcomes.get("imported") == 1, f"imports recorded: {outcomes}")
    summary = {
        "sku": fixture.sku, "store_order": order["id"], "sale": binding["sale_order_id"][1],
        "notifications": {
            "genuine, accepted first": 1,
            "genuine, sent by the store on its own": len(natural) - 1,
            "test deliveries (1 exact repeat, 2 concurrent, 6 new IDs)": 9,
            "genuine echo of our own store update": len(events) - len(natural) - 11,
            "late test replays after delivery": 2,
        },
        "outcomes": outcomes, "received_before_delivery": len(before_delivery),
        "table": [dict(zip(("point", *COLUMNS), (name, *values), strict=True)) for name, values in rows],
    }
    save_evidence("replay", summary)
    print("\nNotifications")
    for label, count in summary["notifications"].items():
        print(f"  {count:>3}  {label}")
    print(f"  {len(events):>3}  recorded in Odoo, outcomes: {outcomes}")
    print(f"\nInspect: {ODOO_URL}/odoo/action-order_relay.relay_order_action/{binding['id']}")
    print(f"OK: store order #{order['number']} is {binding['sale_order_id'][1]}, delivered once and completed in the store")


if __name__ == "__main__":
    main()
