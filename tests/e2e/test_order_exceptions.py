import pytest
from playwright.sync_api import expect

from common import ODOO_URL, STORE_URL, Odoo, OdooError, new_sku, wait_for

SCREEN = f"{ODOO_URL}/odoo/order-exceptions"
ORDERS = f"{ODOO_URL}/odoo/action-order_relay.relay_order_action"


def binding(api, order):
    found = api.search_read("relay.order", [("external_id", "=", str(order["id"]))], [
        "issue_code", "state", "sale_order_id", "picking_ids"])
    return found[0] if found else None


def open_order(page, order):
    """Find the order through the queue's own search and open it."""
    page.goto(SCREEN)
    # The screen's first answer may still be on its way. The one that counts was asked for with this number.
    with page.expect_response(lambda answer: "get_workspace" in answer.url and answer.request.post_data_json[
            "params"]["kwargs"]["search"] == order["number"]):
        page.get_by_role("searchbox", name="Search the queue").fill(order["number"])
    page.locator(f"[data-order='#{order['number']}']").click()
    detail = page.get_by_role("region", name="Selected order")
    expect(detail.get_by_role("heading", name=f"Store order #{order['number']}")).to_be_visible()
    return detail


def server_error(message):
    return {"jsonrpc": "2.0", "error": {"code": 200, "message": "Odoo Server Error", "data": {
        "name": "odoo.exceptions.UserError", "message": message}}}


def edit_answer(route, edit):
    """Let the real server answer, then change what the page is told."""
    # Playwright sends this request itself, past the browser's address mapping.
    response = route.fetch(url=route.request.url.replace(ODOO_URL, "http://gateway:8069"))
    answer = response.json()
    edit(answer["result"])
    route.fulfill(response=response, json=answer)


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
    # The queue shows the oldest orders first, and earlier runs may have left more than one page of them.
    page.get_by_role("searchbox", name="Search the queue").fill(order["number"])
    expect(page.get_by_text("No match")).to_be_visible()
    page.get_by_role("button", name="Check store now").click()
    expect(page.locator(f"[data-order='#{order['number']}']")).to_be_visible(timeout=45_000)
    detail = open_order(page, order)
    expect(detail).to_contain_text("Missing in Odoo")

    def free():
        return operator_api("product.product", "read", [product["id"]], ["free_qty"])[0]["free_qty"]

    detail.get_by_role("button", name="Preview import").click()
    expect(detail).to_contain_text("Nothing has changed yet")
    row = detail.get_by_role("row", name=product["sku"])
    expect(row).to_contain_text("2 ordered")
    expect(row.get_by_role("cell")).to_have_text(["10", "8"])
    expect(detail.get_by_role("row", name="Odoo sale").get_by_role("cell")).to_have_text(["None", "1 confirmed, 25.00 USD"])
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
        "admin": ("relay_store_action", "relay_scan_action"),
        "supervisor": ("relay_order_action", "relay_store_action", "relay_product_map_action", "relay_customer_map_action"),
    }
    for login, actions in screens.items():
        page = sign_in(login)
        for action in actions:
            page.goto(f"{ODOO_URL}/odoo/action-order_relay.{action}")
            row = page.locator(".o_data_row").first
            expect(row).to_be_visible()
            if not action.endswith("_map_action"):  # mappings are edited in the list
                row.locator(".o_data_cell").first.click()
                expect(page.locator(".o_form_view")).to_be_visible()
            expect(page.locator(".o_error_dialog")).to_have_count(0)


def test_counters_match_the_lists_they_open(sign_in):
    page = sign_in("operator")
    for label in ("Needs review", "In fulfillment", "Completed"):
        def compare(label=label):
            page.goto(SCREEN)
            counter = page.locator(".o_relay_count", has_text=label)  # an order's reason can contain the same words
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
    expect(page.get_by_text("No match")).to_have_count(0)

    def broken(route):
        route.fulfill(json=server_error("Database is restarting"))
    page.route("**/get_workspace*", broken)
    page.get_by_role("button", name="Refresh").click()
    expect(page.get_by_role("alert")).to_contain_text("Database is restarting")
    expect(page.get_by_role("region", name="Orders that need review")).to_be_visible()  # the last known state stays
    page.reload()
    expect(page.get_by_role("alert")).to_contain_text("could not be loaded")
    page.unroute("**/get_workspace*")
    page.get_by_role("button", name="Try again").click()
    expect(page.get_by_role("region", name="Orders that need review")).to_be_visible()
    expect(page.get_by_role("alert")).to_have_count(0)


def test_first_load_and_empty_queue(sign_in):
    page = sign_in("operator")
    held = []
    page.route("**/get_workspace*", held.append)
    page.goto(SCREEN)
    expect(page.get_by_role("status")).to_contain_text("Loading the review queue")
    edit_answer(held[0], lambda w: w.update(orders=[], matching=0, review_count=0, issues=[], oldest=None))
    expect(page.get_by_text("Nothing needs review")).to_be_visible()


def test_header_opens_what_it_shows(sign_in, store, operator_api, new_product):
    order = store.order([(new_product("Corner Clip", mapped=False)["external"], 1)])
    known = wait_for("the blocked order", lambda: binding(operator_api, order))
    page = sign_in("operator")

    def as_only_find(workspace):
        workspace["stores"][0]["scan"] = {
            "id": 1, "state": "done", "error": "", "started_at": "2026-01-05 08:00:00", "finished_at": "2026-01-05 08:00:05",
            "seen": 7, "flagged": [known["id"]]}
        workspace["oldest"] = {"id": known["id"], "title": f"#{order['number']}", "since": "2026-01-05 08:00:00"}
    page.route("**/get_workspace*", lambda route: edit_answer(route, as_only_find))
    page.goto(SCREEN)
    page.get_by_role("button", name=f"Oldest: #{order['number']}").click()
    expect(page.get_by_role("heading", name=f"Store order #{order['number']}")).to_be_visible()
    expect(page.locator(".o_relay_store")).to_contain_text("7 orders compared")
    page.get_by_role("button", name="1 sent to review").click()
    expect(page.locator(".o_data_row")).to_have_count(1)
    expect(page.locator(".o_data_row")).to_contain_text(order["number"])
    page.go_back()
    page.get_by_role("button", name="All checks").click()
    expect(page.locator(".o_breadcrumb")).to_contain_text("Store Checks")
    expect(page.locator(".o_facet_value")).to_have_text("Paper & Pine")


def test_store_health_in_words(sign_in):
    """Failing, slow and unconnected stores are shown as such, and a slow check is followed until it ends."""
    state = {}

    def answer(route):
        edit_answer(route, lambda w: (w["stores"][0].update(state["store"]), w["stores"][0]["scan"].update(state["scan"])))
    page = sign_in("admin")
    page.route("**/get_workspace*", answer)
    health = page.locator(".o_relay_store")

    state.update(store={"last_done_at": "2026-01-05 08:00:00"}, scan={"state": "failed", "error": "HTTP 503"})
    page.goto(SCREEN)
    expect(health).to_contain_text("Last check failed")
    expect(health).to_contain_text("HTTP 503. Last complete check")

    state.update(store={"has_credentials": False}, scan={})
    page.get_by_role("button", name="Refresh").click()
    expect(health).to_contain_text("Credentials missing")
    expect(page.get_by_role("button", name="Check store now")).to_have_count(0)
    page.get_by_role("button", name="Add credentials").click()
    expect(page.locator(".o_form_view")).to_contain_text("Consumer secret")

    state.update(store={}, scan={"state": "pending", "error": "", "started_at": "2026-01-05 08:00:00"})
    page.goto(SCREEN)
    expect(health).to_contain_text("Still checking")
    expect(page.get_by_role("button", name="Checking…")).to_be_disabled()
    state.update(scan={"state": "done"})
    expect(health).to_contain_text("orders compared")  # nobody pressed anything
    expect(page.get_by_role("button", name="Check store now")).to_be_enabled()


def test_several_problems_are_solved_one_after_the_other(sign_in, store, operator_api, new_product, shot):
    product = new_product("Leather Bookmark", mapped=False)
    stranger = store.call("POST", "/customers", json={"email": f"{new_sku('c').lower()}@example.com", "first_name": "Synthetic"})
    order = store.order([(product["external"], 2)], customer_id=stranger["id"])
    wait_for("the blocked order", lambda: binding(operator_api, order))
    page = sign_in("supervisor")
    detail = open_order(page, order)
    expect(page.locator(f"[data-order='#{order['number']}']")).to_contain_text("+1 more")
    problems = detail.get_by_role("region", name="Open problems")
    expect(problems.get_by_role("heading")).to_have_text("Product not mapped")
    expect(problems).to_contain_text("problem 1 of 2")
    expect(problems.get_by_role("listitem")).to_contain_text("Customer not mapped")
    shot(page, "two-problems")

    problems.get_by_role("combobox").fill(product["sku"])
    page.get_by_role("option", name=product["name"]).click()
    problems.get_by_role("button", name="Save mapping").click()
    expect(problems.get_by_role("heading")).to_have_text("Customer not mapped")
    expect(problems.get_by_role("listitem")).to_have_count(0)
    expect(detail.get_by_role("heading", level=2)).to_be_focused()

    problems.get_by_role("combobox").fill("Avery")
    page.get_by_role("option", name="Avery Stone").first.click()
    problems.get_by_role("button", name="Save mapping").click()
    expect(problems.get_by_role("heading")).to_have_text("Missing in Odoo")
    assert binding(operator_api, order)["sale_order_id"] is False
    detail.get_by_role("button", name="Preview import").click()
    detail.get_by_role("button", name="Cancel").click()
    expect(detail.get_by_role("button", name="Preview import")).to_be_visible()


def test_existing_sale_is_linked_and_a_stopped_store_update_retried(sign_in, store, operator_api, new_product):
    product = new_product("Drawing Ink")
    order = store.order([(product["external"], 2)], status="pending")  # not paid yet, so nothing is imported
    buyer = operator_api.search_read("relay.customer.map", [("external_customer_id", "=", str(order["customer_id"]))], ["partner_id"])[0]
    sale = operator_api("sale.order", "create", {
        "partner_id": buyer["partner_id"][0], "client_order_ref": f"PINE-{order['id']}",
        "order_line": [(0, 0, {"product_id": product["id"], "product_uom_qty": 2, "price_unit": 12.5})]})
    operator_api("sale.order", "action_confirm", [sale])
    store.call("PUT", f"/orders/{order['id']}", json={"status": "processing"})
    wait_for("the review", lambda: (binding(operator_api, order) or {}).get("issue_code") == "existing_sale")
    expect(open_order(sign_in("operator"), order)).to_contain_text("Only a supervisor can link a sale")
    page = sign_in("supervisor")
    detail = open_order(page, order)
    detail.get_by_role("button", name="Link existing sale").click()
    expect(detail.get_by_role("status")).to_contain_text("no new sale was created")
    linked = binding(operator_api, order)
    assert linked["sale_order_id"][0] == sale

    # Put on hold in the store and delivered in Odoo: two problems. Once the store agrees again, one is left.
    store.call("PUT", f"/orders/{order['id']}", json={"status": "on-hold"})
    Odoo("warehouse")("stock.picking", "button_validate", linked["picking_ids"])
    wait_for("the stopped update", lambda: operator_api.search_read(
        "relay.outbound", [("order_id", "=", linked["id"]), ("state", "=", "failed")], ["id"]))
    store.call("PUT", f"/orders/{order['id']}", json={"status": "processing"})
    operator_api("relay.order", "action_check", [linked["id"]])
    page.get_by_role("button", name="Refresh").click()
    expect(detail.get_by_role("region", name="Open problems").get_by_role("heading")).to_have_text("Store not updated")
    detail.get_by_role("button", name="Retry store update").click()
    expect(detail.get_by_role("status")).to_contain_text("The store update is queued")
    wait_for("the store order to be completed", lambda: store.call("GET", f"/orders/{order['id']}")["status"] == "completed")


def test_refused_and_overtaken_actions(sign_in, store, operator_api, new_product):
    order = store.order([(new_product("Letter Opener", mapped=False)["external"], 1)])
    known = wait_for("the blocked order", lambda: binding(operator_api, order))
    page = sign_in("supervisor")
    detail = open_order(page, order)

    # A refusal is explained in place, what was typed stays, and the buttons work again.
    page.route("**/action_close*", lambda route: route.fulfill(json=server_error("The store could not be read, so nothing changed.")))
    detail.get_by_role("button", name="Close order").click()
    reason = detail.get_by_label("Why does this order need no further work?")
    expect(reason).to_be_focused()
    reason.fill("Sold at the counter")
    detail.get_by_role("button", name="Close order").click()
    expect(detail.get_by_role("alert")).to_contain_text("Not done. The store could not be read")
    expect(reason).to_have_value("Sold at the counter")
    expect(reason).to_be_focused()
    page.keyboard.press("Escape")
    expect(detail.get_by_role("button", name="Close order")).to_be_focused()
    page.unroute("**/action_close*")

    # While an action runs, nothing can be pressed twice.
    held = []
    page.route("**/action_preview*", held.append)
    preview = detail.get_by_role("button", name="Preview import")
    preview.click()
    expect(preview).to_be_disabled()
    expect(detail.locator("article")).to_have_attribute("aria-busy", "true")
    held[0].continue_()
    expect(preview).to_be_enabled()

    # Someone else solves the order. The screen says so instead of offering the old buttons.
    Odoo("supervisor")("relay.order", "action_close", [known["id"]], "Handled by phone")
    page.get_by_role("button", name="Refresh").click()
    expect(detail.get_by_role("status")).to_contain_text("Solved in the meantime")
    expect(detail).to_contain_text("No open problems")
    expect(detail.get_by_role("button", name="Close order")).to_have_count(0)


def test_arrow_keys_move_through_the_queue(sign_in, store, operator_api, new_product):
    product = new_product("Paper Clip", mapped=False)
    for _ in range(2):
        order = store.order([(product["external"], 1)])
        wait_for("the blocked order", lambda order=order: binding(operator_api, order))
    page = sign_in("operator")
    page.goto(SCREEN)
    search = page.get_by_role("searchbox", name="Search the queue")
    search.fill(product["sku"])
    cards = page.locator(".o_relay_card")
    expect(cards).to_have_count(2)
    search.press("ArrowDown")
    expect(cards.nth(0)).to_be_focused()
    page.keyboard.press("ArrowDown")
    expect(cards.nth(1)).to_be_focused()
    page.keyboard.press("Home")
    page.keyboard.press("End")
    page.keyboard.press("Enter")
    detail = page.get_by_role("region", name="Selected order")
    expect(detail).to_be_focused()
    expect(cards.nth(1)).to_have_attribute("aria-current", "true")


def assert_not_covered(locator):
    """On the screen, and nothing lies over it. Playwright's own viewport check does not notice what covers an element."""
    assert locator.evaluate("""(element) => {
        const { left, top, width, height } = element.getBoundingClientRect();
        return element.contains(document.elementFromPoint(left + width / 2, top + height / 2));
    }"""), f"{locator} is covered or outside the screen"


def test_long_queue_keeps_the_order_in_view(sign_in):
    """The queue scrolls on its own, so an order opened far down is not shown above the visible part."""
    page = sign_in("viewer", height=500)
    page.goto(SCREEN)
    cards = page.locator(".o_relay_card")
    wait_for("some orders in review", lambda: page.reload() or cards.first.wait_for() or cards.count() >= 5)
    cards.last.click()
    expect(page.get_by_role("region", name="Selected order").get_by_role("heading", level=2)).to_be_in_viewport()
    expect(page.get_by_role("button", name="Refresh")).to_be_in_viewport()

    # On a phone the page scrolls as a whole. The order starts at its top, and its actions stay on top while scrolling.
    page = sign_in("operator", width=390, height=500)
    page.goto(SCREEN)
    cards = page.locator(".o_relay_card")
    cards.last.click()
    detail = page.get_by_role("region", name="Selected order")
    expect(detail).to_be_focused()
    assert_not_covered(detail.get_by_role("button", name="Back to queue"))
    assert_not_covered(detail.get_by_role("heading", level=2))
    page.mouse.move(200, 300)
    for distance in (400, -60):  # Odoo brings its own bar back when the reader scrolls up
        page.mouse.wheel(0, distance)
        page.wait_for_timeout(500)
        assert_not_covered(detail.locator(".o_relay_bar").get_by_role("button").first)


def test_order_form_shows_all_problems_and_leads_to_the_review(sign_in, store, operator_api, new_product):
    product = new_product("Envelope", mapped=False)
    stranger = store.call("POST", "/customers", json={"email": f"{new_sku('c').lower()}@example.com", "first_name": "Synthetic"})
    order = store.order([(product["external"], 1)], customer_id=stranger["id"])
    known = wait_for("the blocked order", lambda: binding(operator_api, order))
    page = sign_in("viewer")
    page.goto(f"{ORDERS}/{known['id']}")
    problems = page.locator(".o_field_widget[name=issue_ids]")
    expect(problems).to_contain_text("Product not mapped")
    expect(problems).to_contain_text("Customer not mapped")
    page.get_by_role("button", name="Review this order").click()
    expect(page.get_by_role("heading", name=f"Store order #{order['number']}")).to_be_visible()
    expect(page.get_by_text("You can view orders but not change them")).to_be_visible()
    page.get_by_role("link", name="Full record").click()
    expect(page.locator(".o_form_view")).to_contain_text(f"#{order['number']}")


# Text below a contrast of 4.5:1, icons below 3:1, and anything to press that is lower than 24 pixels.
HARD_TO_USE = """() => {
    const parse = (c) => { const [r, g, b, a = 1] = c.match(/[\\d.]+/g).map(Number); return [r, g, b, a]; };
    const over = (top, under) => under.map((c, i) => i === 3 ? 1 : top[i] * top[3] + c * (1 - top[3]));
    const light = (c) => c.slice(0, 3).map((v) => v / 255).map((v) => v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4)
        .reduce((sum, v, i) => sum + v * [.2126, .7152, .0722][i], 0);
    const behind = (element) => {
        const layers = [];
        for (let e = element; e; e = e.parentElement) layers.unshift(parse(getComputedStyle(e).backgroundColor));
        return layers.reduce((under, top) => over(top, under), [255, 255, 255, 1]);
    };
    const visible = (e) => e.getClientRects().length && !e.closest("[disabled], .visually-hidden");
    const found = [];
    for (const e of [...document.querySelectorAll(".o_relay *")].filter(visible)) {
        const text = [...e.childNodes].some((n) => n.nodeType === 3 && n.textContent.trim());
        if (text || e.matches("i.fa")) {
            const back = behind(e), [low, high] = [light(over(parse(getComputedStyle(e).color), back)), light(back)].sort((a, b) => a - b);
            const contrast = (high + .05) / (low + .05);
            if (contrast < (text ? 4.5 : 3)) found.push(`${contrast.toFixed(2)}:1 ${e.className} ${e.textContent.trim().slice(0, 30)}`);
        }
        if (e.matches("button, a, input, select") && e.getBoundingClientRect().height < 24) found.push(`low: ${e.textContent.trim()}`);
    }
    return found;
}"""


def test_contrast_and_target_size(sign_in, store, operator_api, new_product):
    order = store.order([(new_product("Sealing Wax", mapped=False)["external"], 1)])
    wait_for("the blocked order", lambda: binding(operator_api, order))
    page = sign_in("supervisor")
    detail = open_order(page, order)
    expect(detail.get_by_role("button", name="Save mapping")).to_be_visible()
    assert page.evaluate(HARD_TO_USE) == []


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
    expect(card).to_be_focused()
    page.keyboard.press("Enter")
    expect(detail).to_be_focused()
    page.keyboard.press("Escape")
    expect(card).to_be_focused()
