"""Seed the walkthrough example once: a two-line order whose second SKU has no mapping (A06)."""
from common import Odoo, Store, wait_for

MARK = "_orderrelay_walkthrough"


def main():
    store, operator = Store(), Odoo("operator")
    for order in store.call("GET", "/orders", params={"per_page": 100, "order": "asc", "orderby": "id"}):
        if any(meta["key"] == MARK for meta in order["meta_data"]):
            print(f"Walkthrough order #{order['number']} already exists")
            return
    order = store.order([(store.product("NB-A5-DOT"), 1), (store.product("PEN-GEL-BK"), 3)],
                        meta_data=[{"key": MARK, "value": "blocked"}])
    found = wait_for("the blocked order in the review queue", lambda: operator.search_read(
        "relay.order", [("external_id", "=", str(order["id"])), ("issue_code", "=", "product_unmapped")], ["issue_detail"]))
    print(f"Walkthrough order #{order['number']} waits for review: {found[0]['issue_detail']}")


if __name__ == "__main__":
    main()
