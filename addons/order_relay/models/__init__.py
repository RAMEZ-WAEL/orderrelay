# The mixins come first: a model cannot inherit one that is not registered yet.
from . import (
    relay_job_mixin,
    relay_store,
    relay_mapping,
    relay_issue,
    relay_order,
    relay_order_line,
    relay_order_workspace,
    relay_preview,
    relay_log,
    relay_event,
    relay_outbound,
    relay_scan,
    sale_order,
    stock_picking,
)
