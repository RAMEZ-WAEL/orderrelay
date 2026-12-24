import pytest
from playwright.sync_api import expect

from common import ODOO_URL, STORE_URL, Odoo, OdooError, wait_for

SCREEN = f"{ODOO_URL}/odoo/order-exceptions"


def binding(api, order):
    found = api.search_read("relay.order", [("external_id", "=", str(order["id"]))], [
        "issue_code", "state", "sale_order_id", "picking_ids"])
    return found[0] if found else None


def open_order(page, order):
    """Find the order through the queue's own search and open it."""
    page.goto(SCREEN)
    with page.expect_response("**/get_workspace*"):  # otherwise the click could come before the search
        page.get_by_role("searchbox", name="Search the queue").fill(order["number"])
    page.locator(f"[data-order='#{order['number']}']").click()
    detail = page.get_by_role("region", name="Selected order")
    expect(detail.get_by_role("heading", name=f"Store order #{order['number']}")).to_be_visible()
    return detail


def test_operator_recovers_a_missed_order(sign_in, store_admin, store, operator_api, new_product, shot):
    """A05 and A11, live: dropped notification, scan, preview, approval, native records, store result."""
    product = new_product("Grid Notebook")
    order = store.order([(product["external"], 2)], meta_data=[{"key": "_orderrelay_drop_notification", "value": "yes"}])
    assert binding(operator_api, order) is None
    store_admin.goto(f"{STORE_URL}/wp-admin/admin.php?page=wc-orders&action=edit&id={order['id']}")
    expect(store_admin.locator("#order_status")).to_have_value("wc-processing")
    shot(store_admin, "source-order")

    page = sign_in("operator")
    page.goto(SCREEN)
    page.get_by_role("button", name="Check store now").click()
    expect(page.locator(f"[data-order='#{order['number']}']")).to_be_visible(timeout=45_000)
    detail = open_order(page, order)
    expect(detail).to_contain_text("Missing in Odoo")

    def free():
        return operator_api("product.product", "read", [product["id"]], ["free_qty"])[0]["free_qty"]

    detail.get_by_role("button", name="Preview import").click()
    expect(detail).to_contain_text("Nothing has changed yet")
    row = detail.get_by_role("row", name=product["sku"])
    expect(row.get_by_role("cell")).to_have_text(["2", "10", "8"])
    assert (binding(operator_api, order)["sale_order_id"], free()) == (False, 10)
    shot(page, "recovery-preview")

    detail.get_by_label("Reason for approval").fill("Notification was lost")
    detail.get_by_role("button", name="Approve import").click()
    expect(detail.get_by_role("status")).to_contain_text("Imported as S")
    expect(row.get_by_role("cell")).to_have_text(["2", "2", "2", "0", "8"])
    linked = binding(operator_api, order)
    assert linked["issue_code"] is False and len(linked["picking_ids"]) == 1 and free() == 8

    detail.get_by_role("link", name=linked["sale_order_id"][1]).click()
    expect(page.locator("[name=relay_order_id]").last).to_contain_text(f"#{order['number']}")
    expect(page.locator(".o_form_view")).to_contain_text(product["name"])
    shot(page, "odoo-sale")

    page.goto(SCREEN)
    page.get_by_role("button", name="Check store now").click()
    expect(page.get_by_role("button", name="Check store now")).to_be_enabled(timeout=45_000)
    assert binding(operator_api, order) == linked, "a second check adds nothing"

    # The warehouse finishes in its own screen, with no OrderRelay role.
    warehouse = sign_in("warehouse")
    warehouse.goto(f"{ODOO_URL}/odoo/action-stock.stock_picking_action_picking_type/{linked['picking_ids'][0]}")
    warehouse.get_by_role("button", name="Validate").click()
    expect(warehouse.locator(".o_statusbar_status [aria-checked=true]")).to_have_text("Done")
    shot(warehouse, "odoo-transfer")
    wait_for("the store order to be completed", lambda: store.call("GET", f"/orders/{order['id']}")["status"] == "completed")

    store_admin.reload()
    expect(store_admin.locator("#order_status")).to_have_value("wc-completed")
    shot(store_admin, "store-completed")


def test_supervisor_maps_what_the_operator_could_not(sign_in, store, operator_api, new_product, shot):
    """A06 and A11, live: a two-line order stays out until its second SKU is mapped, then arrives whole."""
    known, unknown = new_product("Ruled Notebook"), new_product("Brass Ruler", mapped=False)
    order = store.order([(known["external"], 1), (unknown["external"], 3)])
    wait_for("the blocked order", lambda: (binding(operator_api, order) or {}).get("issue_code") == "product_unmapped")

    page = sign_in("operator")
    detail = open_order(page, order)
    expect(detail).to_contain_text("Not mapped to an Odoo product")
    expect(detail.get_by_role("button", name="Save mapping")).to_have_count(0)
    expect(detail.get_by_role("button", name="Close order")).to_have_count(0)
    detail.get_by_role("button", name="Request mapping").click()
    detail.get_by_label("Note for the supervisor").fill("New ruler, not in the catalogue import")
    detail.get_by_role("button", name="Send request").click()
    expect(detail).to_contain_text("Mapping requested by Omar Operator")
    shot(page, "blocked-order")

    page = sign_in("supervisor")
    detail = open_order(page, order)
    detail.get_by_role("combobox").fill(unknown["sku"])
    page.get_by_role("option", name=unknown["name"]).click()
    detail.get_by_role("button", name="Save mapping").click()
    expect(detail.get_by_role("status")).to_contain_text("Mapping saved")
    detail.get_by_role("button", name="Preview import").click()
    detail.get_by_role("button", name="Approve import").click()
    expect(detail.get_by_role("status")).to_contain_text("Imported as S")

    linked = binding(operator_api, order)
    lines = operator_api.search_read("sale.order.line", [("order_id", "=", linked["sale_order_id"][0])], ["product_id", "product_uom_qty"])
    assert {line["product_id"][0]: line["product_uom_qty"] for line in lines} == {known["id"]: 1, unknown["id"]: 3}
    again = operator_api("relay.order", "action_approve", [linked["id"]], 0, "")
    assert again["status"] == "no_change" and binding(operator_api, order) == linked


def test_viewer_looks_but_cannot_act(sign_in, store, operator_api, new_product):
    order = store.order([(new_product("Cork Board", mapped=False)["external"], 1)])
    known = wait_for("the blocked order", lambda: binding(operator_api, order))
    page = sign_in("viewer")
    detail = open_order(page, order)
    expect(page.get_by_role("button", name="Check store now")).to_have_count(0)
    expect(detail.get_by_role("button", name="Preview import")).to_have_count(0)
    viewer = Odoo("viewer")
    for method, args in (("action_preview", []), ("action_close", ["x"]), ("write", [{"state": "completed"}])):
        with pytest.raises(OdooError, match="AccessError"):
            viewer("relay.order", method, [known["id"]], *args)


def test_users_without_a_role_have_no_way_in(sign_in):
    page = sign_in("warehouse")
    page.locator(".o_navbar_apps_menu button").click()
    expect(page.get_by_role("menuitem", name="Inventory")).to_be_visible()
    expect(page.get_by_role("menuitem", name="OrderRelay")).to_have_count(0)
    with pytest.raises(OdooError, match="AccessError"):
        Odoo("warehouse")("relay.order", "get_workspace")


def test_native_screens_open_for_each_role(sign_in):
    """Lists and forms read related records, so they are opened with few rights as well as many."""
    screens = {
        "viewer": ("relay_order_action", "relay_event_action", "relay_scan_action"),
        "supervisor": ("relay_order_action", "relay_store_action", "relay_product_map_action", "relay_customer_map_action"),
    }
    for login, actions in screens.items():
        page = sign_in(login)
        for action in actions:
            page.goto(f"{ODOO_URL}/odoo/action-order_relay.{action}")
            row = page.locator(".o_data_row").first
            expect(row).to_be_visible()
            if action in ("relay_order_action", "relay_store_action"):
                row.locator(".o_data_cell").first.click()
                expect(page.locator(".o_form_view")).to_be_visible()
            expect(page.locator(".o_error_dialog")).to_have_count(0)


def test_counters_match_the_lists_they_open(sign_in):
    page = sign_in("operator")
    for label in ("Needs review", "In fulfillment", "Completed"):
        def compare(label=label):
            page.goto(SCREEN)
            counter = page.get_by_role("button", name=label)
            count = int(counter.locator("strong").inner_text())
            counter.click()
            expect(page.locator(".o_breadcrumb")).to_contain_text(label)
            if not count:
                return page.locator(".o_view_nocontent").is_visible() or page.locator(".o_data_row").count() == 0
            page.locator(".o_data_row").first.wait_for()
            return page.locator(".o_pager_limit").inner_text() == str(count)
        # Other tests create orders at the same time, so one comparison may straddle a change.
        wait_for(f"'{label}' to match its list", compare)


def test_empty_and_error_states(sign_in):
    page = sign_in("operator")
    page.goto(SCREEN)
    page.get_by_role("searchbox", name="Search the queue").fill("no-such-order")
    expect(page.get_by_text("No match")).to_be_visible()
    page.get_by_role("button", name="Clear filters").click()
    page.route("**/get_workspace*", lambda route: route.fulfill(json={
        "jsonrpc": "2.0", "error": {"code": 200, "message": "x", "data": {"name": "x", "message": "Database is restarting"}}}))
    page.get_by_role("button", name="Refresh").click()
    expect(page.get_by_role("alert")).to_contain_text("Database is restarting")
    page.unroute("**/get_workspace*")
    page.get_by_role("button", name="Try again").click()
    expect(page.get_by_role("region", name="Orders that need review")).to_be_visible()


def test_narrow_screen_and_keyboard(sign_in, store, operator_api, new_product, shot):
    order = store.order([(new_product("Pocket Notebook with a rather long product name", mapped=False)["external"], 1)])
    wait_for("the blocked order", lambda: binding(operator_api, order))
    page = sign_in("operator", width=390, height=844)
    page.goto(SCREEN)
    page.get_by_role("searchbox", name="Search the queue").fill(order["number"])
    card = page.locator(f"[data-order='#{order['number']}']")
    expect(page.locator(".o_relay_card")).to_have_count(1)
    shot(page, "narrow-queue")
    card.focus()
    page.keyboard.press("Enter")
    detail = page.get_by_role("region", name="Selected order")
    expect(detail).to_be_focused()
    expect(card).to_be_hidden()
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 0, f"the page scrolls sideways by {overflow}px"
    shot(page, "narrow-detail")
    detail.get_by_role("button", name="Back to queue").click()
    expect(card).to_be_visible()
