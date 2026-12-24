"""Small WooCommerce REST v3 client with an explicit error taxonomy.

The base URL always comes from store configuration, never from a payload, and redirects are refused,
so a store response cannot steer credentials to another host.
"""
import json as jsonlib
import time
from datetime import datetime
from urllib.parse import urlsplit

import requests

TIMEOUT = (5, 15)  # connect, silence between two chunks (seconds)
ANSWER_DEADLINE = 30  # whole answer; three requests stay well inside a worker's 120-second lease
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class StoreError(Exception):
    """Base class. Messages are safe to show and store: no URL query, body or credential."""


class StoreUnavailable(StoreError):
    """Nothing is known to have happened, or nothing can have happened. Safe to retry."""


class AmbiguousWrite(StoreUnavailable):
    """A write was sent and its result is unknown. Read the destination before deciding anything."""


class StoreRejected(StoreError):
    """The store refused the request. Repeating it unchanged will not help."""


class OrderNotFound(StoreRejected):
    pass


class WooClient:
    def __init__(self, base_url, key, secret, ca_bundle=None, session=None):
        parts = urlsplit(base_url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.query:
            raise StoreRejected("The store address must be a plain https:// URL")
        self._base = f"{base_url.rstrip('/')}/wp-json/wc/v3"
        self._auth = (key, secret)
        self._verify = ca_bundle or True
        self._session = session or requests.Session()
        self._session.trust_env = False  # ignore proxy and .netrc settings of the host process

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self._session.close()

    def _request(self, method, path, params=None, json=None):
        writing = method != "GET"
        try:
            response = self._session.request(
                method, f"{self._base}{path}", params=params, json=json, auth=self._auth,
                verify=self._verify, timeout=TIMEOUT, allow_redirects=False, stream=True)
            with response:
                body = self._read(response)
        except requests.exceptions.SSLError:
            raise StoreUnavailable("The store certificate could not be verified") from None
        except requests.exceptions.ConnectTimeout:
            raise StoreUnavailable("The store did not accept the connection in time") from None
        except requests.exceptions.RequestException as error:
            kind = AmbiguousWrite if writing else StoreUnavailable
            raise kind(f"No answer from the store ({type(error).__name__})") from None
        status = response.status_code
        if status == 404:
            raise OrderNotFound("The store has no such order")
        if status in (408, 429) or status >= 500:
            kind = AmbiguousWrite if writing and status != 429 else StoreUnavailable
            raise kind(f"The store is temporarily failing (HTTP {status})")
        if status in (401, 403):
            raise StoreRejected(f"The store refused the integration credentials (HTTP {status})")
        if not 200 <= status < 300:
            raise StoreRejected(f"The store refused the request (HTTP {status})")
        if body is None:
            raise StoreRejected("The store response is too large")
        try:
            return jsonlib.loads(body)
        except ValueError:
            kind = AmbiguousWrite if writing else StoreUnavailable
            raise kind("The store answered with something other than JSON") from None

    @staticmethod
    def _read(response):
        """The body, or None if it is too large. Stops early instead of filling memory or outliving the lease."""
        deadline, chunks, size = time.monotonic() + ANSWER_DEADLINE, [], 0
        for chunk in response.iter_content(64 * 1024):
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                return None
            if time.monotonic() > deadline:
                raise requests.exceptions.ReadTimeout("the answer took too long")
            chunks.append(chunk)
        return b"".join(chunks)

    def get_order(self, order_id: str) -> dict:
        return self._request("GET", f"/orders/{int(order_id)}")

    def list_modified_orders(self, after: datetime, before: datetime, exclude=(), limit=50) -> list[dict]:
        """First ``limit`` orders with after < modified < before, oldest first. Both bounds are UTC."""
        params = {
            "modified_after": after.strftime("%Y-%m-%dT%H:%M:%S"),
            "modified_before": before.strftime("%Y-%m-%dT%H:%M:%S"),
            "dates_are_gmt": "true",
            "orderby": "modified",
            "order": "asc",
            "status": "any",
            "per_page": limit,
        }
        if exclude:
            params["exclude"] = ",".join(str(int(i)) for i in exclude)
        orders = self._request("GET", "/orders", params=params)
        if not isinstance(orders, list):
            raise StoreUnavailable("The store did not return a list of orders")
        return orders

    def complete_order(self, order_id: str, meta_key: str, reference: str) -> dict:
        return self._request("PUT", f"/orders/{int(order_id)}", json={
            "status": "completed",
            "meta_data": [{"key": meta_key, "value": reference}],
        })
