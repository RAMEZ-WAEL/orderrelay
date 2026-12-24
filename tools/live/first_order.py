"""One real order, end to end: store -> notification -> REST read -> Odoo sale and transfer (A02)."""
from common import ODOO_URL, Odoo, Store, captured_deliveries, expect, save_evidence, wait_for


def main():
    store, operator = Store(), Odoo("operator")
    lines = [(store.product("NB-A5-DOT"), 1), (store.product("PLN-27-NVY"), 1)]
    placed = store.order(lines)
    print(f"Store order #{placed['number']} created: {placed['currency']} {placed['total']}, status {placed['status']}")
    domain = [("external_id", "=", str(placed["id"]))]
    fields = ["state", "issue_code", "issue_detail", "sale_order_id", "picking_ids", "source_total", "store_id"]
    order = wait_for("the order in Odoo", lambda: next(iter(operator.search_read(
        "relay.order", [*domain, "|", ("sale_order_id", "!=", False), ("issue_code", "!=", False)], fields)), None))
    expect(order["sale_order_id"], f"not imported: {order['issue_code']} {order['issue_detail']}")
    sale = operator("sale.order", "read", [order["sale_order_id"][0]], [
        "name", "state", "amount_total", "client_order_ref", "warehouse_id", "currency_id", "order_line"])[0]
    sale_lines = operator("sale.order.line", "read", sale["order_line"], ["product_id", "product_uom_qty", "price_total"])
    pickings = operator("stock.picking", "read", order["picking_ids"], ["name", "state", "picking_type_code", "move_ids"])
    moves = operator("stock.move", "read", pickings[0]["move_ids"], ["product_id", "product_uom_qty", "quantity", "state"])
    natural = captured_deliveries(placed["id"])
    print(f"Genuine notifications sent by the store: {[(d['headers']['X-WC-Webhook-Topic'], d['status']) for d in natural]}")
    print(f"Odoo sale {sale['name']} ({sale['state']}) {sale['currency_id'][1]} {sale['amount_total']}, ref {sale['client_order_ref']}")
    print(f"Transfer {pickings[0]['name']} ({pickings[0]['state']}): {[(m['product_id'][1], m['quantity']) for m in moves]}")
    expect(natural and all(d["status"] == 200 for d in natural), "no accepted genuine notification")
    expect(len(pickings) == 1 and pickings[0]["state"] == "assigned", "expected one reserved transfer")
    expect(sale["state"] == "sale" and abs(sale["amount_total"] - float(placed["total"])) < 0.005, "totals differ")
    expect(sorted(m["quantity"] for m in moves) == sorted(float(i["quantity"]) for i in placed["line_items"]), "quantities differ")
    expect(len(sale_lines) == len(placed["line_items"]), "line count differs")
    save_evidence("first_order", {"store_order": placed["id"], "sale": sale, "pickings": pickings, "moves": moves,
                                  "notifications": [{k: d[k] for k in ("sent_at", "status")} for d in natural]})
    print(f"Open it: {ODOO_URL}/odoo/action-order_relay.relay_order_action/{order['id']}")
    print(f"Store order #{placed['number']} is {sale['name']} with {pickings[0]['name']}, "
          f"{sale['currency_id'][1]} {sale['amount_total']:.2f}")


if __name__ == "__main__":
    main()
