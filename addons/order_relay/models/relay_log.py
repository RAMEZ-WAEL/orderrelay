from odoo import fields, models


class RelayLog(models.Model):
    """Append-only history of one order. No role, the integration included, may edit or delete it."""

    _name = "relay.log"
    _description = "Order history"
    _order = "id desc"

    order_id = fields.Many2one("relay.order", required=True, index=True, ondelete="cascade", readonly=True)
    company_id = fields.Many2one(related="order_id.company_id", store=True, index=True)
    kind = fields.Selection([
        ("info", "Information"), ("success", "Success"), ("warning", "Needs attention"), ("person", "Decision"),
    ], required=True, default="info", readonly=True)
    message = fields.Char(required=True, readonly=True)
    actor_id = fields.Many2one("res.users", required=True, readonly=True, ondelete="restrict")
