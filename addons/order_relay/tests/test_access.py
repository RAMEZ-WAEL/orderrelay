from odoo import Command
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger

from .common import RelayCase

RELAY_MODELS = ["store", "product.map", "customer.map", "order", "order.line", "issue", "event", "outbound", "scan", "preview", "log"]


@tagged("post_install", "-at_install", "order_relay")
class TestAccess(RelayCase):
    """A10: roles, companies and forged values."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.other = cls.make_setup(cls.env, "other")
        cls.both = new_test_user(
            cls.env, "relay_both", groups="order_relay.group_supervisor", company_id=cls.company.id,
            company_ids=[Command.set((cls.company | cls.other.company).ids)])

    def test_same_store_id_in_two_companies_stays_separate(self):
        self.shop.add(100, [(501, 0, 2, "12.50")])
        self.notify(100, "one", b"same")
        self.notify(100, "one", b"same", store=self.other.store)
        self.drain()
        mine, theirs = self.binding(100), self.binding(100, self.other.store)
        self.assertEqual((mine.sale_order_id.company_id, theirs.sale_order_id.company_id), (self.company, self.other.company))
        self.assertEqual(mine.sale_order_id.order_line.product_id, self.notebook)
        self.assertEqual(theirs.sale_order_id.order_line.product_id, self.other.notebook)
        self.assertEqual((self.stock(), self.stock(self.other.notebook, self.other)), ((10, 2, 8), (10, 2, 8)))

    def test_companies_do_not_leak(self):
        self.import_order()
        self.shop.add(300, [(502, 0, 1, "3.20")])
        self.notify(300, store=self.other.store)
        self.drain()
        foreign = self.binding(300, self.other.store)
        workspace = self.env["relay.order"].with_user(self.viewer).get_workspace()
        self.assertEqual((workspace["review_count"], workspace["orders"]), (0, []))
        with self.assertRaises(AccessError):
            foreign.with_user(self.operator).get_detail()
        with self.assertRaises(AccessError):
            foreign.with_user(self.operator).action_preview()
        with self.assertRaises(AccessError):
            self.other.store.with_user(self.operator).action_check_now()
        orders = self.env["relay.order"].with_user(self.both)
        only_mine = orders.with_context(allowed_company_ids=self.company.ids).get_workspace()
        everything = orders.with_context(allowed_company_ids=(self.company | self.other.company).ids).get_workspace()
        self.assertEqual((only_mine["review_count"], everything["review_count"]), (0, 1))

    def test_without_a_role_nothing_is_visible(self):
        order = self.import_order()
        for model in RELAY_MODELS:
            with self.subTest(model), self.assertRaises(AccessError):
                self.env[f"relay.{model}"].with_user(self.outsider).search([])
        with self.assertRaises(AccessError):
            self.env["relay.order"].with_user(self.outsider).get_workspace()
        self.assertNotIn("relay_order_id", order.sale_order_id.with_user(self.outsider).fields_get())

    def test_people_cannot_write_connector_records(self):
        order = self.import_order()
        records = {
            "order": order, "order.line": order.line_ids, "event": order.event_ids[:1], "log": order.log_ids[:1]}
        for user in (self.viewer, self.operator, self.supervisor):
            for model, record in records.items():
                with self.subTest(user=user.login, model=model):
                    with self.assertRaises(AccessError):
                        record.with_user(user).write({"company_id": self.other.company.id})
                    with self.assertRaises(AccessError):
                        record.with_user(user).unlink()
            with self.assertRaises(AccessError):
                self.env["relay.order"].with_user(user).create({"store_id": self.store.id, "external_id": "1"})
            with self.assertRaises(AccessError):
                self.store.with_user(user).write({"warehouse_id": self.other.warehouse.id})

    def test_history_is_append_only_even_for_the_integration(self):
        log = self.import_order().log_ids[:1].with_user(self.integration)
        for change in (lambda: log.write({"message": "x"}), log.unlink):
            with self.assertRaises(AccessError):
                change()

    def test_roles_gate_every_action(self):
        order = self.import_order(lines=[(502, 0, 1, "3.20")])
        calls = {
            "action_preview": (), "action_approve": (1,), "action_check": (), "action_request_fix": (),
            "action_retry_store_update": (), "action_map_product": (order.line_ids.id, self.pen.id),
            "action_map_customer": (self.partner.id,), "action_link_sale": (), "action_close": ("because",)}
        supervisor_only = {"action_map_product", "action_map_customer", "action_link_sale", "action_close"}
        for name, args in calls.items():
            for user in (self.viewer, self.outsider, *([self.operator] if name in supervisor_only else [])):
                with self.subTest(action=name, user=user.login), self.assertRaises(AccessError):
                    getattr(self.as_user(order, user), name)(*args)

    def test_mapping_rules(self):
        Map = self.env["relay.product.map"].with_user(self.supervisor)
        with self.assertRaises(AccessError):
            self.env["relay.product.map"].with_user(self.operator).create({
                "store_id": self.store.id, "external_product_id": "9", "product_id": self.pen.id})
        with self.assertRaises(UserError):
            Map.create({"store_id": self.store.id, "external_product_id": "9", "product_id": self.other.pen.id})
        with self.assertRaises(AccessError):
            Map.create({"store_id": self.other.store.id, "external_product_id": "9", "product_id": self.pen.id})
        for bad in ("abc", "01", "-1", "", "٣"):
            with self.subTest(bad), self.assertRaises(ValidationError):
                Map.create({"store_id": self.store.id, "external_product_id": bad, "product_id": self.pen.id})
        existing = Map.search([("external_product_id", "=", "501")])
        with self.assertRaises(UserError):
            existing.write({"external_product_id": "777"})
        with self.assertRaises(UserError):
            existing.write({"store_id": self.store.id})

    def test_database_enforces_identity(self):
        order = self.import_order()
        import psycopg2
        with mute_logger("odoo.sql_db"), self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            self.env.cr.execute(
                "INSERT INTO relay_order (store_id, company_id, external_id, state) VALUES (%s, %s, '100', 'new')",
                [self.store.id, self.company.id])
        with mute_logger("odoo.sql_db"), self.assertRaises(psycopg2.IntegrityError), self.env.cr.savepoint():
            self.env.cr.execute(
                "INSERT INTO relay_order (store_id, company_id, external_id, state, sale_order_id) VALUES (%s, %s, '101', 'new', %s)",
                [self.store.id, self.company.id, order.sale_order_id.id])

    def test_secrets_are_write_only(self):
        admin = self.env.ref("base.user_admin")
        store = self.store.with_user(admin).with_context(allowed_company_ids=self.company.ids)
        admin.company_ids += self.company
        for name in ("webhook_secret", "api_key", "api_secret"):
            with self.subTest(name), self.assertRaises(AccessError):
                store.read([name])
            self.assertNotIn(name, store.fields_get())
        self.assertFalse(store.new_api_secret)
        store.new_api_secret = "cs_next"
        self.assertEqual(self.store.sudo().api_secret, "cs_next")
        self.assertNotIn("cs_next", str(store.read()))
        saved = store.web_save({"new_api_key": "ck_next"}, {"new_api_key": {}, "name": {}})
        self.assertNotIn("ck_next", str(saved), "saving must not echo the secret to the browser")
        with self.assertRaises(AccessError):
            self.store.with_user(self.supervisor).read(["intake_key"])

    def test_store_configuration_is_consistent(self):
        with self.assertRaises(ValidationError):
            self.store.integration_user_id = self.env.ref("base.user_admin")
        with self.assertRaises(ValidationError):
            self.store.integration_user_id = self.other.integration
        with self.assertRaises(ValidationError):
            self.store.base_url = "http://store.test"
        with self.assertRaises(UserError):
            self.store.warehouse_id = self.other.warehouse
        with self.assertRaises(ValidationError):
            self.store.currency_id = self.env.ref("base.EUR")
        self.import_order()
        with self.assertRaises(UserError):
            self.store.code = "NEW"

    def test_actor_cannot_be_forged_through_the_context(self):
        order = self.import_order(lines=[(502, 0, 1, "3.20")])
        self.as_user(order, self.operator).with_context(relay_actor_id=self.supervisor.id).action_request_fix("x")
        self.assertEqual(order.log_ids[0].actor_id, self.operator)

    def test_viewer_sees_numbers_but_cannot_open_documents(self):
        order = self.import_order()
        detail = order.with_user(self.viewer).get_detail()
        self.assertEqual((detail["sale"]["can_open"], detail["lines"][0]["reserved"]), (False, 2))
        self.assertFalse(any(detail["actions"].values()))
        self.assertNotIn("picking_ids", order.with_user(self.viewer).fields_get())
        self.assertTrue(order.with_user(self.operator).picking_ids)

    def test_only_administrators_are_sent_to_the_store_settings(self):
        admin = self.env.ref("base.user_admin")
        admin.company_ids += self.company
        for user, allowed in ((self.viewer, False), (self.supervisor, False), (admin, True)):
            orders = self.env["relay.order"].with_user(user).with_context(allowed_company_ids=self.company.ids)
            [store] = orders.get_workspace()["stores"]
            self.assertEqual((store["name"], store["can_configure"]), (self.store.name, allowed))

    def test_viewer_can_search_by_sale_number(self):
        """The queue shows the sale's number to viewers, so searching must not need access to sales."""
        order = self.import_order()
        order._raise_issue("status_conflict", "For the test")
        queue = self.env["relay.order"].with_user(self.viewer)
        for text in (order.sale_order_id.name, order.number):
            self.assertEqual([card["id"] for card in queue.get_workspace(search=text)["orders"]], order.ids)
        self.assertFalse(queue.get_workspace(search="no-such-sale")["orders"])
        listed = queue.web_search_read([], {"number": {}, "sale_order_id": {"fields": {"display_name": {}}}})["records"]
        self.assertEqual(listed[0]["sale_order_id"]["display_name"], order.sale_order_id.name)
        for user, offered in ((self.viewer, False), (self.operator, True)):
            search_view = self.env["relay.order"].with_user(user).get_view(view_type="search")["arch"]
            self.assertEqual('name="sale_order_id"' in search_view, offered)
