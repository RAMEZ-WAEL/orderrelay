"""Shared access to the two running systems, over HTTP only and as ordinary users."""
import base64
import hashlib
import hmac
import json
import os
import random
import string
import time
from pathlib import Path

import requests

CA = "/etc/orderrelay/ca.pem"
STORE = "https://store.orderrelay.internal/wp-json/wc/v3"
INTAKE = f"https://odoo.orderrelay.internal/order_relay/webhook/{os.environ['RELAY_INTAKE_KEY']}"
ODOO = "http://odoo:8069"
DATABASE = "orderrelay"
ODOO_URL, STORE_URL = os.environ["ODOO_PUBLIC_URL"], os.environ["STORE_PUBLIC_URL"]


class Divergence(SystemExit):
    """The running systems do not show what the scenario promises."""

    def __init__(self, message):
        super().__init__(f"\nDIVERGENCE: {message}")


class OdooError(Exception):
    """An error Odoo reported to the caller, such as AccessError."""

    def __init__(self, name, message):
        super().__init__(f"{name}: {message}")
        self.name = name


def expect(condition, message):
    if not condition:
        raise Divergence(message)


def wait_for(description, probe, timeout=60, interval=0.5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := probe():
            return value
        time.sleep(interval)
    raise Divergence(f"timed out after {timeout}s waiting for {description}")


class Store:
    """WooCommerce REST with the demo tools key. The integration's own key never leaves Odoo."""

    def __init__(self):
        self.http = requests.Session()
        self.http.auth = (os.environ["TOOLS_API_KEY"], os.environ["TOOLS_API_SECRET"])
        self.http.verify = CA

    def call(self, method, path, **kwargs):
        response = self.http.request(method, f"{STORE}{path}", timeout=90, **kwargs)
        if not response.ok:
            raise Divergence(f"store {method} {path}: HTTP {response.status_code} {response.text[:300]}")
        return response.json()

    def product(self, sku):
        """(product id, variation id) for a SKU."""
        found = self.call("GET", "/products", params={"sku": sku, "status": "any"})
        expect(found, f"the store has no product {sku}")
        product = found[0]
        return (product["parent_id"], product["id"]) if product.get("parent_id") else (product["id"], 0)

    def buyer(self):
        found = self.call("GET", "/customers", params={"email": "avery.stone@example.com", "role": "all"})
        expect(found, "the synthetic buyer is missing")
        return found[0]["id"]

    def order(self, lines, status="processing", **values):
        """Create a paid-looking order through the supported API. No payment gateway is involved."""
        items = [
            {"product_id": product, "variation_id": variation, "quantity": quantity}
            for (product, variation), quantity in lines]
        billing = {"first_name": "Avery", "last_name": "Stone", "email": "avery.stone@example.com"}
        return self.call("POST", "/orders", json={
            "status": status, "customer_id": self.buyer(), "billing": billing, "line_items": items, **values})


class Odoo:
    """Signed-in web session: the same authentication, access checks and RPC route the browser uses."""

    def __init__(self, login):
        password = os.environ["ODOO_ADMIN_PASSWORD" if login == "admin" else "PERSONA_PASSWORD"]
        self.http = requests.Session()
        session = self._post("/web/session/authenticate", {"db": DATABASE, "login": login, "password": password})
        self.uid = session["uid"]

    def _post(self, route, params):
        response = self.http.post(f"{ODOO}{route}", json={"jsonrpc": "2.0", "params": params}, timeout=60)
        answer = response.json()
        if "error" in answer:
            data = answer["error"].get("data", {})
            raise OdooError(data.get("name", ""), data.get("message", ""))
        return answer.get("result")  # Odoo omits the key when a method returns None

    def __call__(self, model, method, *args, **kwargs):
        return self._post("/web/dataset/call_kw", {"model": model, "method": method, "args": args, "kwargs": kwargs})

    def search_read(self, model, domain, fields, **kwargs):
        return self(model, "search_read", domain, fields, **kwargs)


def captured_deliveries(order_id):
    """Genuine webhook deliveries for one order, recorded by the store as it sent them."""
    files = Path("/captures").glob(f"{int(order_id)}-*.json")
    return sorted((json.loads(f.read_text()) for f in files), key=lambda d: d["sent_at"])


def sign(body):
    secret = os.environ["RELAY_WEBHOOK_SECRET"].encode()
    return base64.b64encode(hmac.new(secret, body, hashlib.sha256).digest()).decode()


def deliver(body, headers):
    headers = {name: str(value) for name, value in headers.items()}
    response = requests.post(INTAKE, data=body, headers=headers, verify=CA, timeout=60)  # as long as WooCommerce waits
    return response.status_code, response.json()


def new_sku(prefix):
    """Letters only: the queue searches SKUs and order numbers, so a digit could match someone else's order."""
    return f"{prefix}-{''.join(random.choices(string.ascii_uppercase, k=8))}"


def save_evidence(name, data):
    Path(f"/evidence/{name}.json").write_text(json.dumps(data, indent=2, default=str) + "\n")
