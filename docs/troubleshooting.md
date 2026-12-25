# Troubleshooting

## Orders

| You see | Cause | What to do |
| --- | --- | --- |
| An order does not arrive | Its notification was lost, or WooCommerce's scheduler is not running | **Check store now** in Order Exceptions finds it without a notification |
| No order arrives any more | WooCommerce disables a webhook after more than five failed deliveries in a row, for example while Odoo was down | Set the webhook to active again in WooCommerce (`make demo` does it for the demo), then **Check store now** |
| **Store could not be read** | Network, certificate, credentials or a store in maintenance | Read the explanation on the order, correct it, then **Check again** |
| **Not enough stock** | Less is free than ordered | Receive or count stock in Odoo, then preview again |
| **Changed in the store** | Someone edited the order after the import | Bring the sale in line, then **Check again** |
| **Charges or refunds not supported** | Shipping, tax, coupon, fee, discount or refund | Handle it by hand. A supervisor closes the order with a reason |
| **Delivery does not match** | Less was delivered than ordered and no transfer is open, or goods came back | Create or correct the transfer, then **Check again** |
| **Store not updated** | The update failed for good or the store order changed | Look at the order in the store, then **Retry store update** |
| "Something changed since the preview" | The store, a mapping or the plan changed, or the preview is older than 15 minutes | Preview again |
| A retry comes up to a minute late | Odoo starts scheduled actions with a precision of one minute | Nothing |

## Demo

| You see | What to do |
| --- | --- |
| A port is busy | The next free port is chosen on the first start. `make credentials` shows the address in use |
| `make demo` stops with "Not ready" or a failed container | `make doctor`, then `docker compose ls` for this copy's project name and `docker compose -p <name> logs <service>` |
| A store check takes long | The store database is slow on a busy disk. Close other heavy programs |
| "ORDERRELAY_CPUS is the most processors one service may use" | The variable holds something else than a number from 0.1 up. Correct it or remove it |
| You want a fresh start | `make remove`, then `make demo` |

## Where to look

- **The order's history** shows every decision and problem. **Show notifications** adds what the store sent.
- **Activity** lists all notifications and store checks with their attempts and errors.
- **The Odoo log** has one line per job:

```text
OrderRelay: job=relay.event ids=41,42 store=1 ms=183 result=ok
OrderRelay: job=relay.outbound ids=7 store=1 ms=15021 result=No answer from the store (ReadTimeout)
```

Log lines and error texts contain no credentials, request bodies or customer data.
