"""Prepare a missed order (A05): the store has it, its notifications were dropped, Odoo knows nothing.

Stops there on purpose. Finding, previewing and approving it is the operator's part, in the browser.
"""
from common import ODOO_URL, Odoo, Store, expect

# An order with this mark is not announced while it is open.
SILENT = {"key": "_orderrelay_drop_notification", "value": "yes"}


def drop_order(store, lines):
    """Create an ordinary order whose notifications never leave the store."""
    return store.order(lines, meta_data=[SILENT])


def main():
    store, operator = Store(), Odoo("operator")
    product = operator.search_read("product.product", [("default_code", "=", "NB-A5-DOT")], ["free_qty"])[0]
    if product["free_qty"] < 2:
        # Demo stock runs out after a few rounds. Count more in, as a warehouse would.
        admin = Odoo("admin")
        warehouse = admin.search_read("relay.store", [("code", "=", "PINE")], ["warehouse_id"])[0]["warehouse_id"][0]
        location = admin("stock.warehouse", "read", [warehouse], ["lot_stock_id"])[0]["lot_stock_id"][0]
        quant = admin.search_read("stock.quant", [
            ("product_id", "=", product["id"]), ("location_id", "=", location)], ["quantity"])[0]
        admin("stock.quant", "write", [quant["id"]], {"inventory_quantity": quant["quantity"] + 10}, context={"inventory_mode": True})
        admin("stock.quant", "action_apply_inventory", [quant["id"]])
    order = drop_order(store, [(store.product("NB-A5-DOT"), 2)])
    known = operator.search_read("relay.order", [("external_id", "=", str(order["id"]))], ["id"])
    expect(not known, "Odoo already knows this order; its notification was not dropped")
    print(f"""Store order #{order['number']} exists ({order['currency']} {order['total']}, 2 x NB-A5-DOT). Its notifications were dropped.
Odoo has no record of it.

Next, in the browser:
  1. Open {ODOO_URL}/odoo/order-exceptions and sign in as operator (make credentials).
  2. Click "Check store now". Order #{order['number']} appears as "Missing in Odoo".
  3. Select it, then click "Preview import". Stock and sales are still unchanged.
  4. Click "Approve import". One sale and one reserved transfer appear, with links.
  5. Click "Check store now" again. Nothing is added.""")


if __name__ == "__main__":
    main()
