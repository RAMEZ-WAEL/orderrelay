"""Break the real store for one order, and read what really reached it.

Works on the test stack only. The other half is deploy/store/mu-plugins/orderrelay-faults.php.
"""
import json
import uuid
from contextlib import contextmanager
from pathlib import Path


def fault_file(order_id):
    return Path(f"/faults/{int(order_id)}.json")


def arm(order_id, **steps):
    """arm(16, PUT=["hold"]): what the integration's next requests with each method meet.

    "normal"       answered as usual
    "hold"         WooCommerce does the work, but the answer is kept back until disarm()
    "cut"          WooCommerce does the work, but only half of its JSON arrives, with HTTP 200
    "refuse"       WooCommerce refuses the change with HTTP 400

    WooCommerce never sees the request:
    "unavailable"  HTTP 503
    "drop"         the connection closes without an answer
    "html"         HTTP 200 with a web page
    "other"        HTTP 200 with another order, the one named by other=17
    """
    plan = uuid.uuid4().hex
    partial = fault_file(order_id).with_suffix(".tmp")
    partial.write_text(json.dumps({"id": plan, **steps}))
    partial.rename(fault_file(order_id))
    return plan


def disarm(order_id):
    fault_file(order_id).unlink(missing_ok=True)


@contextmanager
def armed(order_id, **steps):
    plan = arm(order_id, **steps)
    try:
        yield plan
    finally:
        disarm(order_id)


def journal(order_id, event=None, **values):
    """The store's own record of one order, oldest first, optionally only entries with these values.

    event="request": every REST call the integration made (method, answer, and the plan it was armed with, if any).
    event="status":  every status change in WooCommerce, by anyone (user, from, to).
    """
    file = Path(f"/captures/{int(order_id)}.journal")
    lines = file.read_text().splitlines() if file.exists() else []
    wanted = values if event is None else {"event": event, **values}
    return [e for e in map(json.loads, lines) if all(e.get(k) == v for k, v in wanted.items())]
