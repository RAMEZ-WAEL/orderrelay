# Interfaces

OrderRelay has one public HTTP endpoint, calls four WooCommerce REST requests, and offers a set of role-checked methods to
its own screen.

## Webhook intake

`POST /order_relay/webhook/<intake key>`

The intake key identifies the store. An administrator finds the full path on the store form. It is not a secret that proves
anything: every message also needs a valid signature.

| Header | Rule |
| --- | --- |
| `X-WC-Webhook-Signature` | Base64 of HMAC-SHA256 over the raw body with the store's webhook secret, compared in constant time |
| `X-WC-Webhook-Topic` | `order.created` or `order.updated` |
| `X-WC-Webhook-Delivery-ID` | 1 to 64 letters, digits or hyphens |

The body is WooCommerce's order JSON, at most 512 KB. Only `id` and `status` are read. The status is stored for diagnosis
and never applied.

| Answer | Meaning |
| --- | --- |
| `200 {"result": "accepted", "event": 41}` | Stored and committed. The order is processed afterwards |
| `200 {"result": "repeated", "event": 42}` | Same delivery ID and same body as before. Kept as evidence, not processed |
| `200 {"result": "ready"}` | WooCommerce's unsigned check of a new webhook (`webhook_id=<n>`). No effect |
| `400` | Unsupported topic, malformed delivery ID or malformed order |
| `401` | Missing or wrong signature |
| `404` | Unknown intake key |
| `405` | Not a `POST` |
| `413` | Body too large |

Example, with the raw body signed on the command line:

```bash
BODY='{"id": 123, "status": "processing"}'
SIGNATURE=$(printf %s "$BODY" | openssl dgst -sha256 -hmac "$WEBHOOK_SECRET" -binary | base64)
curl -X POST "https://odoo.example.com/order_relay/webhook/$INTAKE_KEY" \
  -H "Content-Type: application/json" -H "X-WC-Webhook-Topic: order.updated" \
  -H "X-WC-Webhook-Delivery-ID: example-1" -H "X-WC-Webhook-Signature: $SIGNATURE" -d "$BODY"
```

## Requests to WooCommerce

REST API v3 over verified HTTPS, with the integration's own key. Redirects are refused, and the address always comes from
the store's configuration.

| Request | Used for |
| --- | --- |
| `GET /orders/<id>` | Every decision about one order, and the read-back after an update |
| `GET /orders?modified_after=…&modified_before=…&orderby=modified&order=asc&exclude=…` | One page of a store check |
| `PUT /orders/<id>` with `status: completed` and one `meta_data` entry | The only write: once per fully delivered order |

| Store answer | Treated as |
| --- | --- |
| Timeout, dropped connection, 408, 429, 5xx, something other than JSON | Temporary. Tried again with growing pauses. After a write, the order is read first |
| 401, 403 | Refused credentials. Tried again until the limit, then shown to a person |
| 404 | The order does not exist. Sent to review |
| Other 4xx on a write | Refused. Not repeated, sent to review |
| Answer over 8 MB | Refused without reading the rest |

A connection attempt may take 5 seconds, silence between two parts of an answer 15 seconds, a whole answer 30 seconds.

## Methods for the screen

Called over Odoo's standard RPC by a signed-in user. Each method checks record access and role itself.

| Method on `relay.order` | Role | Effect |
| --- | --- | --- |
| `get_workspace(search, issue, limit)` | Viewer | Queue, counters, store health |
| `get_detail()` | Viewer | One order: open problems, quantities, documents, history, allowed actions |
| `action_preview()` | Operator | Reads the store and records what would be imported. Creates no sale |
| `action_approve(preview_id, reason)` | Operator | Imports if a fresh read still gives the previewed result. A preview is valid for 15 minutes |
| `action_check()` | Operator | Compares both sides again |
| `action_request_fix(note)` | Operator | Asks a supervisor for a mapping |
| `action_retry_store_update()` | Operator | Queues a failed store update again |
| `action_map_product(line_id, product_id)` | Supervisor | Adds a product mapping |
| `action_map_customer(partner_id)` | Supervisor | Adds a customer mapping |
| `action_link_sale()` | Supervisor | Adopts an existing sale with the same reference and content |
| `action_close(reason)` | Supervisor | Ends automation for the order |

Every `action_…` method returns `{"status", "message", "detail"}`. `relay.store.action_check_now()` starts a store check
(Operator) and returns `{"scan_id"}`.
