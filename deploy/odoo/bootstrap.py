"""Idempotent Odoo seed, run by tools/orderrelay.py inside `odoo shell`.

Expects PARAMS (store seed and local secrets). Every record has an external ID under
`orderrelay_demo`, so a second run finds what the first one created. Stock is counted only once.
"""
import json

from odoo import Command
from odoo.release import version

NS = "orderrelay_demo"
seed = PARAMS["seed"]  # noqa: F821 - injected by the caller


def ensure(name, model, values, update=()):
    """Return the record named `name`, creating it once and refreshing only the `update` fields."""
    record = env.ref(f"{NS}.{name}", raise_if_not_found=False)  # noqa: F821
    if not record:
        record = env[model].create(values)  # noqa: F821
        env["ir.model.data"].create({  # noqa: F821
            "module": NS, "name": name, "model": model, "res_id": record.id, "noupdate": True})
    elif update:
        record.write({key: values[key] for key in update})
    return record


def group(*names):
    return [Command.set([env.ref(name).id for name in names])]  # noqa: F821


env["ir.mail_server"].search([]).active = False  # noqa: F821
admin = env.ref("base.user_admin")  # noqa: F821
company = env.ref("base.main_company")  # noqa: F821
company.write({"name": "Paper & Pine Stationery"})
admin.write({
    "password": PARAMS["ODOO_ADMIN_PASSWORD"],  # noqa: F821
    "group_ids": [Command.link(env.ref("order_relay.group_supervisor").id),  # noqa: F821
                  Command.link(env.ref("sales_team.group_sale_manager").id)]})  # noqa: F821
warehouse = env["stock.warehouse"].search([("company_id", "=", company.id)], limit=1)  # noqa: F821
warehouse.write({"name": "Main Warehouse", "delivery_steps": "ship_only"})
warehouse.out_type_id.reservation_method = "at_confirm"

# A second company proves isolation in the live system: `supervisor` sees both, everyone else one.
other = ensure("company_other", "res.company", {"name": "Northwind Gifts", "currency_id": company.currency_id.id})
personas = {
    "viewer": ("Vera Viewer", ["order_relay.group_viewer"], company),
    "operator": ("Omar Operator", [
        "order_relay.group_operator", "sales_team.group_sale_salesman_all_leads", "stock.group_stock_user"], company),
    "supervisor": ("Sana Supervisor", [
        "order_relay.group_supervisor", "sales_team.group_sale_salesman_all_leads", "stock.group_stock_user"],
        company | other),
    "warehouse": ("Will Warehouse", ["stock.group_stock_user"], company),
}
Users = env["res.users"].with_context(no_reset_password=True)  # noqa: F821
for login, (name, groups, companies) in personas.items():
    user = env.ref(f"{NS}.user_{login}", raise_if_not_found=False)  # noqa: F821
    values = {
        "name": name, "login": login, "password": PARAMS["PERSONA_PASSWORD"],  # noqa: F821
        "group_ids": group(*groups), "company_id": company.id, "company_ids": [Command.set(companies.ids)],
        # Odoo's chat greeting opens on a person's first visit and fills a narrow screen.
        "odoobot_state": "disabled"}
    if user:
        user.write(values)
    else:
        user = Users.create(values)
        env["ir.model.data"].create({  # noqa: F821
            "module": NS, "name": f"user_{login}", "model": "res.users", "res_id": user.id, "noupdate": True})
integration = ensure("user_integration", "res.users", {
    "name": "OrderRelay Integration", "login": "orderrelay-integration", "company_id": company.id,
    "company_ids": [Command.set(company.ids)], "group_ids": group("order_relay.group_integration")})

store = ensure("store", "relay.store", {
    "name": "Paper & Pine", "code": "PINE", "company_id": company.id, "warehouse_id": warehouse.id,
    "currency_id": company.currency_id.id, "integration_user_id": integration.id,
    "base_url": "https://store.orderrelay.internal", "ca_bundle": "/etc/orderrelay/ca.pem",
    "admin_url": f"http://127.0.0.1:{PARAMS['STORE_PORT']}",  # noqa: F821
    "intake_key": PARAMS["RELAY_INTAKE_KEY"],  # noqa: F821
    "new_webhook_secret": PARAMS["RELAY_WEBHOOK_SECRET"],  # noqa: F821
    "new_api_key": PARAMS["RELAY_API_KEY"], "new_api_secret": PARAMS["RELAY_API_SECRET"],  # noqa: F821
}, update=("admin_url",))

names = {"NB-A5-DOT": ("A5 Dotted Notebook", 12.5), "PEN-GEL-BK": ("Black Gel Pen", 3.2),
         "PLN-27-NVY": ("2027 Desk Planner, Navy", 24.0), "PLN-27-SND": ("2027 Desk Planner, Sand", 24.0)}
UNMAPPED = "PEN-GEL-BK"  # left for the supervisor to map in the walkthrough
for sku, (product_id, variation_id) in seed["products"].items():
    name, price = names[sku]
    key = sku.lower().replace("-", "_")
    fresh = not env.ref(f"{NS}.product_{key}", raise_if_not_found=False)  # noqa: F821
    product = ensure(f"product_{key}", "product.product", {
        "name": name, "default_code": sku, "type": "consu", "is_storable": True, "list_price": price,
        "taxes_id": [Command.clear()], "supplier_taxes_id": [Command.clear()]})
    if fresh:
        env["stock.quant"].with_context(inventory_mode=True).create({  # noqa: F821
            "product_id": product.id, "location_id": warehouse.lot_stock_id.id, "inventory_quantity": 10,
        }).action_apply_inventory()
    if sku != UNMAPPED:
        ensure(f"map_{key}", "relay.product.map", {
            "store_id": store.id, "external_product_id": str(product_id), "external_variation_id": str(variation_id),
            "external_sku": sku, "product_id": product.id})
buyer = ensure("buyer", "res.partner", {"name": "Avery Stone (synthetic)", "company_id": company.id})
ensure("map_buyer", "relay.customer.map", {
    "store_id": store.id, "external_customer_id": str(seed["buyer"]["id"]), "partner_id": buyer.id})

env.cr.commit()  # noqa: F821
# Build the web client's bundles now, so the first person to open the demo does not wait for them.
env["ir.qweb"]._pregenerate_assets_bundles()  # noqa: F821
env.cr.commit()  # noqa: F821
print("RESULT " + json.dumps({
    "version": version, "company": company.name, "warehouse": warehouse.name, "store_id": store.id,
    "counts": {m: env[m].search_count([]) for m in (  # noqa: F821
        "relay.store", "relay.product.map", "relay.customer.map", "relay.order", "res.users")}}))
