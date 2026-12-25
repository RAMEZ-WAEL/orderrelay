"""Data of an older release, before and after the update. Runs in `odoo shell`, first on the old code, then on the new.

PARAMS["phase"] is "seed" (create orders in every state, print what a user sees) or "check" (compare, then carry on working).
"""
import json
from unittest.mock import patch

from odoo.addons.order_relay.services import woo_client
from odoo.addons.order_relay.tests.common import RelayFixture
from odoo.addons.order_relay.tests.fake_store import FakeStore

shop = FakeStore()
Order, Event, Outbound = env["relay.order"], env["relay.event"], env["relay.outbound"]  # noqa: F821


def notify(store, *numbers):
    for number in numbers:
        store._as_engine().env["relay.event"]._receive(
            store, topic="order.updated", delivery_id=f"{number}-{shop.clock:%H%M%S}", body=b"%d" % number,
            external_id=str(number), claimed_status="processing")
    env.cr.commit()  # noqa: F821
    Event._drain()
    env.cr.rollback()  # noqa: F821
    env.invalidate_all()  # noqa: F821


def ship(order):
    order.sale_order_id.picking_ids.button_validate()
    env.cr.commit()  # noqa: F821
    Outbound._drain()
    env.cr.rollback()  # noqa: F821
    env.invalidate_all()  # noqa: F821


def picture():
    """What people rely on, read through fields that exist in both versions."""
    return {order.external_id: [
        order.state, order.issue_code or "", order.issue_detail or "", str(order.issue_since or ""), bool(order.next_action),
        order.sale_order_id.name or "", order.sale_order_id.picking_ids.mapped("state"), order.fingerprint or "",
        len(order.log_ids), len(order.event_ids), order.outbound_ids.mapped("state"), order.preview_ids.mapped("state"),
        order.line_ids.mapped("quantity")] for order in Order.search([], order="external_id")}


def order_of(number):
    return Order.search([("external_id", "=", str(number))])


def world(number, *lines, **values):
    shop.add(number, list(lines), **values)


world(1, (501, 0, 1, "12.50"))                       # will be completed
world(2, (501, 0, 2, "12.50"))                       # stays in fulfillment
world(3, (501, 0, 1, "12.50"), (502, 0, 1, "3.20"))  # one product is not mapped
world(4, (501, 0, 1, "12.50"))                       # cancelled in the store after the import
world(5, (501, 0, 1, "12.50"), status="cancelled")   # closed without a sale

with patch.object(woo_client.requests, "Session", side_effect=lambda: shop):
    if PARAMS["phase"] == "seed":  # noqa: F821
        setup = RelayFixture.make_setup(env, "old", company=env.ref("base.main_company"))  # noqa: F821
        env.cr.commit()  # noqa: F821
        notify(setup.store, 1, 2, 3, 4, 5)
        ship(order_of(1))
        shop.change(4, status="cancelled")
        notify(setup.store, 4)
        result = {"picture": picture()}
    else:
        store = env["relay.store"].search([("code", "=", "OLD")])  # noqa: F821
        after = picture()
        shop.orders[1]["status"], shop.orders[4]["status"] = "completed", "cancelled"
        shop.tick(3600)
        issues = {i.order_id.external_id: i.code for i in env["relay.issue"].search([])}  # noqa: F821
        # The updated system goes on with the old data: map, import, deliver, and solve the old conflict.
        env["relay.product.map"].create({  # noqa: F821
            "store_id": store.id, "external_product_id": "502", "external_variation_id": "0",
            "product_id": env["product.product"].search([("name", "=", "Pen old")]).id})  # noqa: F821
        env.cr.commit()  # noqa: F821
        shop.change(3)
        notify(store, 3)
        ship(order_of(2))
        shop.change(4, status="processing")
        notify(store, 4)
        then = {number: [order_of(number).state, order_of(number).issue_code or ""] for number in (1, 2, 3, 4, 5)}
        result = {"picture": after, "issues": issues, "then": then, "carried_on": then == {
            1: ["completed", ""], 2: ["completed", ""], 3: ["open", ""], 4: ["open", ""], 5: ["closed", ""]}}
print("RESULT " + json.dumps(result))
