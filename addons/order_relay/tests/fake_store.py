"""An in-memory WooCommerce that speaks HTTP semantics through a `requests`-like session.

It replaces the network only. WooClient, parsing, error mapping and everything above run unchanged, which
keeps rare failures (a timeout after the write landed, HTTP 503 on page two) exact and repeatable. Live
behaviour is covered separately by tools/live against the real store.
"""
import copy
import io
import json
from collections import Counter
from datetime import datetime, timedelta

import requests

FORMAT = "%Y-%m-%dT%H:%M:%S"


class FakeStore:
    def __init__(self):
        self.orders = {}
        self.calls = Counter()
        self.failures = []  # callables(method, path) -> Exception | int | None, consulted per request
        self.broken = set()  # orders that always answer HTTP 500, while everything else works
        self.clock = datetime(2026, 1, 5, 9, 0, 0)
        self.on_read = None

    # -- Building orders ------------------------------------------------------------------------
    def add(self, order_id, lines, status="processing", customer=7, at=None, **values):
        """lines: [(product id, variation id, quantity, unit price as text)]"""
        items = []
        for index, (product, variation, quantity, price) in enumerate(lines, 1):
            total = f"{quantity * float(price):.2f}"
            items.append({
                "id": order_id * 100 + index, "product_id": product, "variation_id": variation, "sku": f"SKU-{product}-{variation}",
                "name": f"Product {product}", "quantity": quantity, "subtotal": total, "total": total, "total_tax": "0.00"})
        stamp = (at or self.tick()).strftime(FORMAT)
        self.orders[order_id] = {
            "id": order_id, "number": str(order_id), "status": status, "currency": "USD", "customer_id": customer,
            "date_created_gmt": stamp, "date_modified_gmt": stamp,
            "total": f"{sum(float(i['total']) for i in items):.2f}", "total_tax": "0.00", "shipping_total": "0.00",
            "discount_total": "0.00", "line_items": items, "fee_lines": [], "coupon_lines": [], "refunds": [],
            "meta_data": [], "billing": {"first_name": "Private", "email": "private@example.com"}, **values}
        return self.orders[order_id]

    def tick(self, seconds=1):
        self.clock += timedelta(seconds=seconds)
        return self.clock

    def change(self, order_id, touch=True, **values):
        self.orders[order_id].update(values)
        if touch:
            self.orders[order_id]["date_modified_gmt"] = self.tick().strftime(FORMAT)

    def set_quantity(self, order_id, line, quantity):
        order = self.orders[order_id]
        item = order["line_items"][line]
        price = float(item["total"]) / item["quantity"]
        item.update(quantity=quantity, total=f"{quantity * price:.2f}", subtotal=f"{quantity * price:.2f}")
        self.change(order_id, total=f"{sum(float(i['total']) for i in order['line_items']):.2f}")

    def fail(self, *outcomes, method=None):
        """Fail the next matching requests, one outcome each: an HTTP status, an exception, raw bytes or "after"."""
        self.failures += [(method, outcome) for outcome in outcomes]

    # -- requests.Session interface -------------------------------------------------------------
    trust_env = True

    def close(self):
        pass

    def request(self, method, url, params=None, json=None, auth=None, verify=None, timeout=None, allow_redirects=None, stream=None):
        assert url.startswith("https://store.test/wp-json/wc/v3/orders"), url
        assert auth == ("ck_test", "cs_test") and verify and timeout and allow_redirects is False and stream
        self.calls[method] += 1
        outcome = None
        if self.failures and self.failures[0][0] in (None, method):
            outcome = self.failures.pop(0)[1]
        if isinstance(outcome, int):
            return self._response(outcome, {"code": "error", "secret": "must not surface"})
        if isinstance(outcome, bytes):
            return self._response(200, outcome)
        if isinstance(outcome, Exception):
            raise outcome
        order_id = url.partition("/orders/")[2]
        if not order_id:
            return self._response(200, self._list(params))
        if int(order_id) in self.broken:
            return self._response(500, {"code": "plugin_error"})
        order = self.orders.get(int(order_id))
        if order is None:
            return self._response(404, {"code": "woocommerce_rest_shop_order_invalid_id"})
        if method == "PUT":
            order["meta_data"] = json["meta_data"]
            self.change(int(order_id), status=json["status"])
            if outcome == "after":
                raise requests.exceptions.ReadTimeout("answer lost")
        answer = copy.deepcopy(order)
        if method == "GET" and self.on_read:
            self.on_read(int(order_id))
        return self._response(200, answer)

    def _list(self, params):
        assert params["orderby"] == "modified" and params["order"] == "asc" and params["dates_are_gmt"] == "true"
        excluded = {int(i) for i in params.get("exclude", "").split(",") if i}
        found = [
            o for o in self.orders.values()
            if params["modified_after"] < o["date_modified_gmt"] < params["modified_before"] and o["id"] not in excluded]
        found.sort(key=lambda o: (o["date_modified_gmt"], o["id"]))
        return copy.deepcopy(found[:int(params["per_page"])])

    @staticmethod
    def _response(status, data):
        response = requests.Response()
        response.status_code = status
        response.raw = io.BytesIO(data if isinstance(data, bytes) else json.dumps(data).encode())
        return response
