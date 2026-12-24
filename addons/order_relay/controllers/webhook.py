import json
import logging
import re

from odoo import http
from odoo.http import request

from ..services import signature
from ..services.snapshot import InvalidOrder, external_id

_logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 512 * 1024
TOPICS = {"order.created", "order.updated"}


class WebhookController(http.Controller):

    @http.route(
        "/order_relay/webhook/<string:intake_key>", type="http", auth="public", methods=["POST"],
        csrf=False, save_session=False, max_content_length=MAX_BODY_BYTES)
    def receive(self, intake_key, **_params):
        """Authenticate, persist, acknowledge. Odoo commits before the response leaves the server.

        Elevated only to look the store up by its unguessable key and to read its webhook secret; the
        notification itself is written by the integration user.
        """
        http_request = request.httprequest
        store = request.env["relay.store"].sudo().search([("intake_key", "=", intake_key)], limit=1)
        if not store:
            return self._reply(404, "unknown address")
        if (http_request.content_length or 0) > MAX_BODY_BYTES:
            return self._reply(413, "too large")
        if http_request.mimetype == "application/x-www-form-urlencoded":
            # WooCommerce checks a new subscription with an unsigned "webhook_id=<n>" form. It proves
            # nothing, so it is answered and has no effect whatsoever.
            handshake = list(http_request.form) == ["webhook_id"] and http_request.form["webhook_id"].isdigit()
            return self._reply(200, "ready") if handshake else self._reply(400, "unexpected form")

        body = http_request.get_data()
        headers = http_request.headers
        if not signature.is_valid(store.webhook_secret, body, headers.get("X-WC-Webhook-Signature")):
            _logger.warning("OrderRelay: rejected a notification with an invalid signature for store %s", store.id)
            return self._reply(401, "invalid signature")
        topic, delivery_id = headers.get("X-WC-Webhook-Topic", ""), headers.get("X-WC-Webhook-Delivery-ID", "")
        if topic not in TOPICS or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", delivery_id):
            return self._reply(400, "unsupported topic or delivery")
        try:
            payload = json.loads(body)
            order_id = external_id(payload["id"])
            status = payload["status"]
            if not re.fullmatch(r"[a-z-]{1,40}", status):
                raise InvalidOrder("status")
        except (ValueError, TypeError, KeyError, RecursionError):
            _logger.warning("OrderRelay: rejected a malformed notification for store %s", store.id)
            return self._reply(400, "malformed order")
        event = store._as_engine().env["relay.event"]._receive(
            store, topic=topic, delivery_id=delivery_id, body=body, external_id=order_id, claimed_status=status)
        return self._reply(200, "repeated" if event.duplicate_of_id else "accepted", event=event.id)

    @staticmethod
    def _reply(status, result, **extra):
        return request.make_json_response({"result": result, **extra}, status=status)
