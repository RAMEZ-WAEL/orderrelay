import uuid
from unittest.mock import patch

from odoo import Command
from odoo.tests import TransactionCase, new_test_user

from ..services import woo_client
from .fake_store import FakeStore


class RelayFixture:
    """Builds one company's setup. Shared by rolled-back tests and by the committed race test."""

    @classmethod
    def make_setup(cls, env, tag, company=None):
        setup = type("Setup", (), {})()
        usd = env.ref("base.USD")
        usd.active = True
        setup.company = company or env["res.company"].create({"name": f"Relay {tag}", "currency_id": usd.id})
        setup.warehouse = env["stock.warehouse"].search([("company_id", "=", setup.company.id)], limit=1)
        setup.warehouse.out_type_id.reservation_method = "at_confirm"
        setup.integration = new_test_user(
            env, f"integration_{tag}", groups="order_relay.group_integration",
            company_id=setup.company.id, company_ids=[Command.set(setup.company.ids)])
        setup.store = env["relay.store"].create({
            "name": f"Store {tag}", "code": tag.upper()[:8], "company_id": setup.company.id,
            "warehouse_id": setup.warehouse.id, "currency_id": usd.id, "integration_user_id": setup.integration.id,
            "base_url": "https://store.test", "new_api_key": "ck_test", "new_api_secret": "cs_test",
            "new_webhook_secret": "whsec"})
        setup.partner = env["res.partner"].create({"name": f"Buyer {tag}", "company_id": setup.company.id})
        env["relay.customer.map"].create({
            "store_id": setup.store.id, "external_customer_id": "7", "partner_id": setup.partner.id})
        setup.notebook = cls.make_product(env, setup, f"Notebook {tag}", 501, stock=10)
        setup.pen = cls.make_product(env, setup, f"Pen {tag}", 502, stock=10, mapped=False)
        return setup

    @staticmethod
    def make_product(env, setup, name, external_id, variation=0, stock=0, mapped=True):
        product = env["product.product"].create({
            "name": name, "type": "consu", "is_storable": True, "list_price": 12.5,
            "company_id": setup.company.id, "taxes_id": [Command.clear()]})
        if stock:
            env["stock.quant"]._update_available_quantity(product, setup.warehouse.lot_stock_id, stock)
        if mapped:
            env["relay.product.map"].create({
                "store_id": setup.store.id, "external_product_id": str(external_id),
                "external_variation_id": str(variation), "product_id": product.id})
        return product


class RelayCase(RelayFixture, TransactionCase):
    """Background jobs open their own cursors, so the registry runs in test mode throughout."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.main = cls.make_setup(cls.env, "main")
        for name in ("company", "warehouse", "store", "partner", "notebook", "pen", "integration"):
            setattr(cls, name, getattr(cls.main, name))
        companies = {"company_id": cls.company.id, "company_ids": [Command.set(cls.company.ids)]}
        staff = "sales_team.group_sale_salesman_all_leads,stock.group_stock_user"
        cls.viewer = new_test_user(cls.env, "relay_viewer", groups="order_relay.group_viewer", **companies)
        cls.operator = new_test_user(cls.env, "relay_operator", groups=f"order_relay.group_operator,{staff}", **companies)
        cls.supervisor = new_test_user(cls.env, "relay_supervisor", groups=f"order_relay.group_supervisor,{staff}", **companies)
        cls.picker = new_test_user(cls.env, "relay_picker", groups="stock.group_stock_user", **companies)
        cls.outsider = new_test_user(cls.env, "relay_outsider", groups=f"base.group_user,{staff}", **companies)

    def setUp(self):
        super().setUp()
        self.enterContext(self.enter_registry_test_mode())
        self.shop = FakeStore()
        patcher = patch.object(woo_client.requests, "Session", side_effect=lambda: self.shop)
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- Shorthands -----------------------------------------------------------------------------
    def notify(self, order_id, delivery=None, body=None, store=None, topic="order.updated"):
        store = store or self.store
        return store._as_engine().env["relay.event"]._receive(
            store, topic=topic, delivery_id=delivery or uuid.uuid4().hex, body=body or uuid.uuid4().bytes,
            external_id=str(order_id), claimed_status="processing").sudo()

    def drain(self, model="relay.event"):
        self.env.flush_all()
        self.env[model].sudo()._drain()
        self.env.invalidate_all()

    def make_due(self, model):
        self.env[model].sudo().search([("state", "=", "pending")]).next_attempt_at = "2020-01-01 00:00:00"

    def import_order(self, order_id=100, lines=((501, 0, 2, "12.50"),), **values):
        self.shop.add(order_id, lines, **values)
        self.notify(order_id)
        self.drain()
        return self.binding(order_id)

    def binding(self, order_id, store=None):
        return self.env["relay.order"].search([
            ("external_id", "=", str(order_id)), ("store_id", "=", (store or self.store).id)])

    def sales(self, setup=None):
        return self.env["sale.order"].search([("company_id", "=", (setup or self.main).company.id)])

    def stock(self, product=None, setup=None):
        """(on hand, reserved, free), the first two from quants and the last from Odoo's own field."""
        product, warehouse = product or self.notebook, (setup or self.main).warehouse
        quants = self.env["stock.quant"].search([
            ("product_id", "=", product.id), ("location_id", "child_of", warehouse.view_location_id.id)])
        free = product.with_context(warehouse_id=warehouse.id).free_qty
        return sum(quants.mapped("quantity")), sum(quants.mapped("reserved_quantity")), free

    def deliver(self, order, quantity=None, backorder=True):
        """Validate the open transfer as a warehouse user without any OrderRelay role."""
        picking = order.sale_order_id.picking_ids.filtered(lambda p: p.state == "assigned").with_user(self.picker)
        if quantity is not None:
            picking.move_ids.quantity = quantity
            picking.move_ids.picked = True
        context = {"skip_backorder": True}
        if not backorder:
            context["picking_ids_not_to_backorder"] = picking.ids
        picking.with_context(**context).button_validate()
        self.env.invalidate_all()
        return picking

    def as_user(self, order, user):
        return order.with_user(user).with_context(allowed_company_ids=user.company_ids.ids)

    def preview(self, order, user=None):
        return self.as_user(order, user or self.operator).action_preview()

    def approve(self, order, preview, user=None, reason="checked"):
        return self.as_user(order, user or self.operator).action_approve(preview["preview_id"], reason)
