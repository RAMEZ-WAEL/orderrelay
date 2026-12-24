from odoo import api, fields, models

# Listed in the order a person should solve them: an order that cannot be read comes before what it says, and
# retrying a store update comes last because it is pointless while the two sides still disagree.
ISSUES = [
    ("source_missing", "Not found in the store"),
    ("source_invalid", "Unreadable store order"),
    ("store_unreachable", "Store could not be read"),
    ("internal_error", "Processing error"),
    ("status_conflict", "Store status conflict"),
    ("source_changed", "Changed in the store"),
    ("completed_early", "Completed before delivery"),
    ("existing_sale", "Possible existing sale"),
    ("currency_unsupported", "Currency not supported"),
    ("quantity_unsupported", "Quantity not supported"),
    ("product_unmapped", "Product not mapped"),
    ("product_unusable", "Product cannot be fulfilled"),
    ("total_mismatch", "Totals do not agree"),
    ("amounts_unsupported", "Charges or refunds not supported"),
    ("customer_unmapped", "Customer not mapped"),
    ("insufficient_stock", "Not enough stock"),
    ("odoo_refused", "Refused by Odoo"),
    ("missing", "Missing in Odoo"),
    ("delivery_mismatch", "Delivery does not match"),
    ("outbound_failed", "Store not updated"),
]
PRIORITY = {code: position for position, (code, _label) in enumerate(ISSUES)}

NEXT_ACTIONS = {
    "source_missing": "Check whether the order was deleted in the store.",
    "source_invalid": "Inspect the order in the store.",
    "store_unreachable": "Check the store connection, then check again.",
    "internal_error": "Read the server log, then check again.",
    "status_conflict": "Decide with the customer, update the sale or the store, then check again.",
    "source_changed": "Bring the Odoo sale in line with the store order, then check again.",
    "completed_early": "Deliver the goods in Odoo or reopen the order in the store, then check again.",
    "existing_sale": "Compare the existing sale and link it if it is the same order.",
    "currency_unsupported": "Handle this order outside the connector; the store currency is fixed.",
    "quantity_unsupported": "Correct the quantity in the store, then preview again.",
    "product_unmapped": "Map the store product to an Odoo product, then preview again.",
    "product_unusable": "Fix the Odoo product or its mapping, then preview again.",
    "total_mismatch": "Correct the order in the store, then preview again.",
    "amounts_unsupported": "Handle the charge or refund by hand, then let a supervisor close the order.",
    "customer_unmapped": "Map the store customer to an Odoo contact, then preview again.",
    "insufficient_stock": "Receive stock, then preview again.",
    "odoo_refused": "Fix the cause shown, then preview again.",
    "missing": "Preview the import, then approve it.",
    "delivery_mismatch": "Correct the transfer or the sale in Odoo, then check again.",
    "outbound_failed": "Check the store order, then retry the store update.",
}

# Who may withdraw what. Every check reports into its own group and leaves the others alone, so a solved
# problem can never take an unrelated one with it.
ALL_ISSUES = frozenset(PRIORITY)
FULFILLMENT_ISSUES = frozenset({"delivery_mismatch", "outbound_failed"})  # known from Odoo's own documents
SOURCE_ISSUES = ALL_ISSUES - FULFILLMENT_ISSUES  # known from reading the store
MAPPING_ISSUES = frozenset({"product_unmapped", "customer_unmapped"})


class RelayIssue(models.Model):
    """One open problem of one store order. The row exists exactly as long as the problem does.

    What was wrong before and who solved it stays in ``relay.log``.
    """

    _name = "relay.issue"
    _description = "Open problem"
    _order = "order_id, id"

    order_id = fields.Many2one("relay.order", required=True, index=True, ondelete="cascade", readonly=True)
    company_id = fields.Many2one(related="order_id.company_id", store=True, index=True)
    code = fields.Selection(ISSUES, required=True, readonly=True, string="Reason", index=True)
    detail = fields.Char(required=True, readonly=True, string="Explanation")
    since = fields.Datetime(required=True, readonly=True, default=fields.Datetime.now, string="Waiting since")
    next_action = fields.Char(compute="_compute_next_action")

    _one_per_code = models.Constraint("UNIQUE(order_id, code)", "This problem is already open for the order.")

    @api.depends("code")
    def _compute_next_action(self):
        for issue in self:
            issue.next_action = NEXT_ACTIONS.get(issue.code, "")

    def _by_priority(self):
        return self.sorted(lambda issue: PRIORITY[issue.code])
