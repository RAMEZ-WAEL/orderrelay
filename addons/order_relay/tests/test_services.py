from odoo.tests import BaseCase, tagged

from ..services import signature
from ..services.snapshot import InvalidOrder, parse_order
from ..services.woo_client import StoreRejected, WooClient
from .fake_store import FakeStore


@tagged("post_install", "-at_install", "order_relay")
class TestServices(BaseCase):
    def order(self, **values):
        shop = FakeStore()
        return {**shop.add(5, [(501, 0, 2, "12.50"), (502, 9, 1, "3.20")]), **values}

    def test_signature_matches_a_known_vector(self):
        # Computed independently: printf '{"id":1}' | openssl dgst -sha256 -hmac s3cret -binary | base64
        self.assertEqual(signature.sign("s3cret", b'{"id":1}'), "Y92rNNpYOOODVF6ckLQPdKTj2qvF3ZqNSaUYda1LJBg=")

    def test_signature_rejects_anything_else(self):
        good = signature.sign("s3cret", b"body")
        self.assertTrue(signature.is_valid("s3cret", b"body", good))
        for secret, body, given in [
            ("s3cret", b"body ", good), ("other", b"body", good), ("s3cret", b"body", None),
            ("s3cret", b"body", "é"), ("", b"body", signature.sign("", b"body")), (False, b"body", good)]:
            self.assertFalse(signature.is_valid(secret, body, given))

    def test_fingerprint_ignores_status_time_and_number_format(self):
        base = parse_order(self.order()).fingerprint
        same = self.order(status="completed", date_modified_gmt="2030-01-01T00:00:00", total="28.2")
        self.assertEqual(parse_order(same).fingerprint, base)
        self.assertNotEqual(parse_order(self.order(currency="EUR")).fingerprint, base)

    def test_personal_data_is_not_kept(self):
        self.assertNotIn("rivate", repr(parse_order(self.order())))

    def test_malformed_orders_are_rejected(self):
        for change in [
            {"id": 0}, {"id": True}, {"id": "007"}, {"id": "1; DROP"}, {"status": None}, {"total": "NaN"}, {"total": "abc"},
            {"line_items": None}, {"line_items": ["x"]}, {"date_modified_gmt": None}, {"currency": ""}, {"customer_id": "x"}]:
            with self.subTest(change), self.assertRaises(InvalidOrder):
                parse_order(self.order(**change))

    def test_client_accepts_only_plain_https(self):
        for url in ["http://store.test", "https://user:pw@store.test", "https://store.test/?a=1", "file:///etc/passwd"]:
            with self.subTest(url), self.assertRaises(StoreRejected):
                WooClient(url, "k", "s", session=FakeStore())
