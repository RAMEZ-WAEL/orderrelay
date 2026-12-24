import json

from odoo.tests import HttpCase, tagged
from odoo.tools import mute_logger

from ..services.signature import sign
from .common import RelayFixture


@tagged("post_install", "-at_install", "order_relay")
class TestWebhook(RelayFixture, HttpCase):
    """A10 over real HTTP: only authentic, well-formed notifications are stored."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.main = cls.make_setup(cls.env, "main")
        cls.path = f"/order_relay/webhook/{cls.main.store.intake_key}"

    def post(self, body, path=None, **headers):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        defaults = {
            "Content-Type": "application/json", "X-WC-Webhook-Topic": "order.updated",
            "X-WC-Webhook-Delivery-ID": "d1", "X-WC-Webhook-Signature": sign("whsec", body)}
        given = {k.replace("_", "-"): v for k, v in headers.items()}
        return self.url_open(path or self.path, data=body, headers={**defaults, **given})

    def stored(self):
        return self.env["relay.event"].search([("store_id", "=", self.main.store.id)])

    def test_authentic_notification_is_stored_without_personal_data(self):
        body = {"id": 5, "status": "processing", "billing": {"email": "private@example.com"}}
        answer = self.post(body)
        self.assertEqual((answer.status_code, answer.json()["result"]), (200, "accepted"))
        event = self.stored()
        self.assertEqual((event.external_id, event.state, event.create_uid), ("5", "pending", self.main.integration))
        self.assertNotIn("private", str(event.sudo().read()))
        self.assertEqual(self.post(body).json()["result"], "repeated")
        self.assertEqual(self.stored().mapped("outcome"), ["duplicate", False])

    @mute_logger("odoo.addons.order_relay.controllers.webhook")
    def test_rejections_store_nothing(self):
        good = {"id": 5, "status": "processing"}
        body = json.dumps(good).encode()
        self.assertEqual(self.post(body + b" ", X_WC_Webhook_Signature=sign("whsec", body)).status_code, 401)
        self.assertEqual(self.post(good, X_WC_Webhook_Signature="").status_code, 401)
        self.assertEqual(self.post(good, X_WC_Webhook_Signature=sign("other", body)).status_code, 401)
        self.assertEqual(self.post(good, X_WC_Webhook_Topic="order.deleted").status_code, 400)
        self.assertEqual(self.post(good, X_WC_Webhook_Delivery_ID="../../x").status_code, 400)
        self.assertEqual(self.post(good, path="/order_relay/webhook/unknown").status_code, 404)
        malformed = (
            b"{", b"[]", b"null", {"id": "5; x", "status": "processing"}, {"id": 5}, {"id": 5, "status": "<b>"},
            {"id": 0, "status": "x"})
        for bad in malformed:
            with self.subTest(bad):
                self.assertEqual(self.post(bad).status_code, 400)
        self.assertFalse(self.stored())

    def test_oversized_body_is_refused(self):
        self.assertEqual(self.post({"id": 5, "status": "processing", "x": "a" * 600_000}).status_code, 413)
        self.assertFalse(self.stored())

    def test_handshake_has_no_effect(self):
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        self.assertEqual(self.url_open(self.path, data="webhook_id=12", headers=form).status_code, 200)
        self.assertEqual(self.url_open(self.path, data="webhook_id=12&id=5", headers=form).status_code, 400)
        self.assertEqual(self.url_open(self.path).status_code, 405)
        self.assertFalse(self.stored())
