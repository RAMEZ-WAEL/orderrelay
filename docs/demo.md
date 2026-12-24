# Demo script

## 30-second pitch

> Online stores and ERPs lose track of each other. A notification arrives twice and the warehouse ships twice, or it never
> arrives and a paid order is forgotten. OrderRelay connects WooCommerce to Odoo so that each paid order becomes exactly
> one sale, however often the store repeats itself. It also compares both systems, finds the orders that went missing, and
> shows a person what recovery will do before anything changes. I can show you both failures live.

[Watch the browser part](images/walkthrough.webm) (31 seconds, silent). It was recorded on the live demo. Sign-in and one
wait for a busy disk were cut out.

## Before you start

Close other heavy programs. A store check normally takes one to three seconds, but a busy disk can make it much longer.

```bash
make demo          # wait for "OrderRelay is ready"
make credentials
```

Open two browser windows: one signed in as `operator`, one private window as `supervisor`. Run `make recover` just before
the demo and note the order number it prints.

## Three minutes

| Time | Do | Say |
| --- | --- | --- |
| 0:00 | Run `make replay` | "One order, ten notifications, one delivery, one late repeat. These numbers are read from Odoo, not typed in." |
| 0:30 | Point at rows 2, 3 and 5 | "Ten messages, still one sale and two units reserved. The command fails if a number is off." |
| 0:50 | As operator, open **OrderRelay**, click **Check store now** | "This order was paid, but its notification was lost. The check found it." |
| 1:10 | Select the order from `make recover`, click **Preview import** | "Two ordered, what is free now, what will be free after. Nothing has changed yet." |
| 1:25 | Click **Approve import**, then the sale link | "It reads the store again first. If anything had changed, it would refuse. Here are the native sale and transfer." |
| 1:50 | Go back, select the order marked **Product not mapped** | "Two lines, one unknown product. It is never half imported." |
| 2:00 | Click **Request mapping**, write a note, click **Send request** | "An operator can ask, but not decide." |
| 2:10 | As supervisor, open the same order, search for the product in the mapping field, click **Save mapping** | "The supervisor decides which product this is." |
| 2:25 | Click **Preview import**, then **Approve import** | "Both lines arrive together, in one sale." |
| 2:40 | Open [`relay_order.py`](../addons/order_relay/models/relay_order.py) at `_lock_or_create` | "The guarantee is a database constraint and a row lock, tested with two real transactions." |

## Again

`make replay` and `make recover` create new orders each time and can be repeated. The unmapped order exists once. For a
completely fresh demo run `make remove`, then `make demo`.
