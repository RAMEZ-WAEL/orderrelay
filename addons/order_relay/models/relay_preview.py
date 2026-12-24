from datetime import timedelta

from odoo import fields, models

PREVIEW_LIFETIME = timedelta(minutes=15)


class RelayPreview(models.Model):
    """Evidence shown to a person before an import, and the record of what they decided."""

    _name = "relay.preview"
    _description = "Import preview"
    _order = "id desc"

    order_id = fields.Many2one("relay.order", required=True, index=True, ondelete="cascade", readonly=True)
    company_id = fields.Many2one(related="order_id.company_id", store=True, index=True)
    digest = fields.Char(required=True, readonly=True, help="Hash of the store content and of the planned result.")
    requested_by = fields.Many2one("res.users", required=True, readonly=True, ondelete="restrict")
    expires_at = fields.Datetime(
        required=True, readonly=True, default=lambda self: fields.Datetime.now() + PREVIEW_LIFETIME)
    state = fields.Selection(
        [("open", "Waiting for approval"), ("applied", "Applied"), ("stale", "Out of date")],
        required=True, default="open", readonly=True)
    decided_by = fields.Many2one("res.users", readonly=True, ondelete="restrict")
    decided_at = fields.Datetime(readonly=True)
    reason = fields.Char(readonly=True)
    sale_order_id = fields.Many2one("sale.order", readonly=True, ondelete="restrict")

    def _is_usable(self, order):
        return bool(self) and self.order_id == order and self.state == "open" and self.expires_at > fields.Datetime.now()
