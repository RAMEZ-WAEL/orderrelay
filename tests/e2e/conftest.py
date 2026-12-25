"""Real browser, real Odoo, real WooCommerce. Data is created through both products' own APIs."""
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from common import ODOO_URL, STORE_URL, Odoo, Store, new_sku

SHOTS = Path("/evidence/screenshots")
expect.set_options(timeout=20_000)
PAGE_LOAD = 120_000  # the first page after an update builds the web client's bundles, and a busy machine is slow


@pytest.fixture(scope="session")
def browser():
    SHOTS.mkdir(parents=True, exist_ok=True)
    # The page uses the same loopback addresses as a person on the host; inside this container they are
    # mapped to the gateway.
    rules = ", ".join(
        f"MAP {url.removeprefix('http://')} gateway:{port}" for url, port in ((ODOO_URL, 8069), (STORE_URL, 8080)))
    with sync_playwright() as playwright:
        instance = playwright.chromium.launch(args=[f"--host-resolver-rules={rules}"])
        yield instance
        instance.close()


@pytest.fixture
def sign_in(browser):
    """sign_in(login, width) -> page. Any console error or failed page script fails the test."""
    contexts, problems = [], []

    def open_page(login, width=1440, height=900):
        context = browser.new_context(viewport={"width": width, "height": height}, reduced_motion="reduce")
        context.set_default_navigation_timeout(PAGE_LOAD)
        contexts.append(context)
        page = context.new_page()
        page.on("pageerror", lambda error: problems.append(f"{login}: {error}"))
        page.on("console", lambda m: problems.append(f"{login}: {m.text}") if m.type == "error" else None)
        page.goto(f"{ODOO_URL}/web/login")
        page.get_by_label("Email").fill(login)
        page.get_by_label("Password").fill(os.environ["ODOO_ADMIN_PASSWORD" if login == "admin" else "PERSONA_PASSWORD"])
        page.get_by_role("button", name="Log in", exact=True).click()
        page.wait_for_selector(".o_web_client", timeout=PAGE_LOAD)
        return page

    yield open_page
    for context in contexts:
        context.close()
    assert not problems, f"unexplained browser errors: {problems}"


@pytest.fixture
def store_admin(browser):
    """A page signed in to the store's own administration."""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.set_default_navigation_timeout(PAGE_LOAD)
    page = context.new_page()
    page.goto(f"{STORE_URL}/wp-login.php")
    page.locator("#user_login").fill("store-admin")
    page.locator("#user_pass").fill(os.environ["STORE_ADMIN_PASSWORD"])
    page.locator("#wp-submit").click()
    page.wait_for_url("**/wp-admin/**")
    yield page
    context.close()


@pytest.fixture(scope="session")
def store():
    return Store()


@pytest.fixture(scope="session")
def operator_api():
    return Odoo("operator")


@pytest.fixture
def new_product(store):
    """new_product(mapped) -> dict. A SKU of its own with ten units keeps each test's numbers its own."""
    admin = Odoo("admin")
    connection = admin.search_read("relay.store", [("code", "=", "PINE")], ["warehouse_id"])[0]
    location = admin("stock.warehouse", "read", [connection["warehouse_id"][0]], ["lot_stock_id"])[0]["lot_stock_id"][0]

    def create(name, mapped=True):
        sku = new_sku("T")
        listed = store.call("POST", "/products", json={
            "name": name, "sku": sku, "regular_price": "12.50", "manage_stock": True, "stock_quantity": 10})
        product = admin("product.product", "create", {
            "name": name, "default_code": sku, "type": "consu", "is_storable": True, "list_price": 12.5, "taxes_id": [(5,)]})
        quant = admin("stock.quant", "create", {
            "product_id": product, "location_id": location, "inventory_quantity": 10}, context={"inventory_mode": True})
        admin("stock.quant", "action_apply_inventory", [quant])
        if mapped:
            admin("relay.product.map", "create", {
                "store_id": connection["id"], "external_product_id": str(listed["id"]), "external_variation_id": "0",
                "external_sku": sku, "product_id": product})
        return {"sku": sku, "name": name, "external": (listed["id"], 0), "id": product}

    return create


@pytest.fixture
def shot():
    def take(page, name, **options):
        page.screenshot(path=SHOTS / f"{name}.png", **options)
    return take
